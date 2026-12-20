"""Live processing through the existing inbox-job lease and atomic receipt."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

from dashboard.console.inbox import dispatch, jobs, rapid
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as studio
from vera_shared.inbox import live_dispatcher, repo
from vera_shared.timeutil import utc_naive_now

from server_dispatcher.decide import Decision, Ports, decide
from server_dispatcher.trace import SLA_MS

log = logging.getLogger(__name__)
POLL_S = 1
PULSE_INTERVAL = timedelta(seconds=10)


def _route(decision: Decision) -> Row:
    reaction, verdict = decision.reaction, decision.verdict
    linked = None
    if reaction == "assign":
        if decision.linked_task:
            route, linked = "linked", decision.linked_task
        elif verdict and verdict.same_task_id:
            route, reaction = "memory", "needs_owner"
        else:
            proposed = (verdict.task or {}).get("type") if verdict else None
            route = proposed if proposed in dispatch.ROLES else "ops"
    else:
        route = {"reply_needed": "reply", "spam": "noise", "security_alert": "ops",
                 "to_finance": "finance"}.get(reaction, "memory")
    return {"route": route, "linked": linked, "review": reaction == "needs_owner", "save": reaction != "spam",
            "_dispatcher": {"item_id": decision.item_id, "by": decision.decided_by,
                            "reaction": reaction, "attempts": decision.attempts}}


async def _pulse(ports: Ports, last_result: datetime | None, last_item_id: int | None,
                 room_status: str | None, error: str | None) -> None:
    await studio.put(live_dispatcher.KIND, live_dispatcher.KEY, {
        "mode": "live", "queue": ports.queue.queue, "status": "error" if error else "ok",
        "host": os.getenv("DISPATCHER_HOST", "Vera 3 / vera3-dispatcher"), "target_s": SLA_MS / 1000,
        "checked_at": utc_naive_now().isoformat(),
        "last_result_at": last_result.isoformat() if last_result else None,
        "last_item_id": last_item_id, "room_status": room_status,
        "error": error,
    })


async def run_live(ports: Ports, stop: asyncio.Event, heartbeat: Path) -> None:
    last_pulse: datetime | None = None
    last_result: datetime | None = None
    last_item_id: int | None = None
    room_status: str | None = None
    previous_fault: str | None = None
    checked_at: datetime | None = None
    route_fault: str | None = None
    while not stop.is_set():
        ticket: Row | None = None
        fault: str | None = None

        async def agent(row: Row, budget: float) -> Row:
            nonlocal fault
            try:
                async with asyncio.timeout(budget):
                    item = await repo.get("event", str(row["id"]))
                    if item is None:
                        raise LookupError("inbox_item_missing")
                    decision = await decide(item, ports, idem_prefix="d1-live")
            except Exception as exc:
                fault = type(exc).__name__
                raise
            if any(a.get("outcome") == "queue_absent" for a in decision.attempts):
                fault = "queue_absent"
            return _route(decision)

        try:
            cfg = await studio.find("inbox", "config")
            if not cfg or not cfg.get("enabled") or not cfg.get("fast_dispatch"):
                fault = "queue_disabled"
            else:
                if checked_at is None or utc_naive_now() - checked_at >= PULSE_INTERVAL:
                    route_fault = await ports.queue.readiness_error()
                    checked_at = utc_naive_now()
                fault = route_fault
                if fault is None:
                    ticket = await jobs.reserve(jobs.INPUT)
                    if ticket:
                        async with asyncio.timeout(10):
                            receipt = await rapid.process_event(ticket, agent=agent)
                        if fault:
                            checked_at = None
                        elif receipt is not None:
                            last_result = utc_naive_now()
                            last_item_id = receipt.item_id
                            room_status = receipt.room_status or room_status
            now = utc_naive_now()
            if fault != previous_fault or last_pulse is None or now - last_pulse >= PULSE_INTERVAL:
                await _pulse(ports, last_result, last_item_id, room_status, fault)
                last_pulse, previous_fault = now, fault
                if not fault:
                    await asyncio.to_thread(heartbeat.touch)
        except Exception as exc:
            log.warning("live pass failed: %s", type(exc).__name__)
            with suppress(Exception):
                if ticket:
                    await jobs.retry(jobs.INPUT, ticket, exc)
                await _pulse(ports, last_result, last_item_id, room_status, type(exc).__name__)
            last_pulse, previous_fault = None, type(exc).__name__
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), POLL_S)
