"""Live processing through the existing inbox-job lease and atomic receipt."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

from vera_shared.db import studio_items as studio
from vera_shared.inbox import job_lease as jobs
from vera_shared.inbox import live_dispatcher
from vera_shared.inbox import repo as repo
from vera_shared.inbox.contracts import DispatcherReceipt, Row
from vera_shared.inbox.dispatch_core.decide import Ports
from vera_shared.inbox.dispatch_core.decide_row import _route as _route
from vera_shared.inbox.dispatch_core.decide_row import (
    _route_unplaced as _route_unplaced,
)
from vera_shared.inbox.dispatch_core.decide_row import decide_row
from vera_shared.inbox.dispatch_core.trace import SLA_MS
from vera_shared.office import question_handoff
from vera_shared.timeutil import utc_naive_now

from server_dispatcher.accounting import outcome_of, record_usage
from server_dispatcher.delivery_loop import start_deliveries
from server_dispatcher.runtime import DecisionAgent, InboxRuntime, ProcessEvent

log = logging.getLogger(__name__)
POLL_S = 1
PARALLEL = 4
PULSE_INTERVAL = timedelta(seconds=10)
LEASE_RENEW_S = 4
TARGET_S = SLA_MS / 1000
OWNER_PAUSED = "owner_paused"


class LiveLeaseLost(RuntimeError):
    """The reserved inbox job has moved to another worker."""


async def _keep_lease(ticket: Row) -> None:
    while True:
        await asyncio.sleep(LEASE_RENEW_S)
        if not await jobs.renew(jobs.INPUT, ticket):
            raise LiveLeaseLost


async def _process(ticket: Row, agent: DecisionAgent, *, process_event: ProcessEvent) -> DispatcherReceipt | None:
    work = asyncio.create_task(process_event(ticket, agent=agent, target_s=TARGET_S))
    keep = asyncio.create_task(_keep_lease(ticket))
    try:
        done, _ = await asyncio.wait((work, keep), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        keep.result()
        raise LiveLeaseLost
    finally:
        for task in (work, keep):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, keep, return_exceptions=True)


async def _pulse(ports: Ports, last_result: datetime | None, last_item_id: int | None,
                 room_status: str | None, error: str | None) -> None:
    paused = error == OWNER_PAUSED
    await studio.put(live_dispatcher.KIND, live_dispatcher.KEY, {
        "mode": "live", "queue": ports.queue.queue, "status": "paused" if paused else "error" if error else "ok",
        "control_version": live_dispatcher.CONTROL_VERSION, "delivery_queue": True,
        "host": os.getenv("DISPATCHER_HOST", "Vera 3 / vera3-dispatcher"), "target_s": TARGET_S,
        "checked_at": utc_naive_now().isoformat(),
        "last_result_at": last_result.isoformat() if last_result else None,
        "last_item_id": last_item_id, "room_status": room_status,
        "error": None if paused else error,
    })


async def _handle(ports: Ports, ticket: Row, *,
                  process_event: ProcessEvent) -> tuple[DispatcherReceipt | None, datetime, str | None]:
    fault: str | None = None
    usage: list[Row] = []

    async def agent(row: Row, budget: float) -> Row:
        nonlocal fault, usage
        try:
            result, decision = await decide_row(ports, ticket, row, budget)
        except Exception as exc:
            fault = type(exc).__name__
            raise
        if decision is None:
            return result
        # Without the second queue the service still works: such inputs go to DOT and Duet.
        if any(a.get("outcome") == "queue_absent" and a.get("queue") == ports.queue.queue
               for a in decision.attempts):
            fault = "queue_absent"
        usage = decision.usage
        return result

    try:
        async with asyncio.timeout(TARGET_S + 1):
            receipt = await _process(ticket, agent, process_event=process_event)
    except asyncio.CancelledError:
        with suppress(Exception):
            await jobs.give_back(ticket)
        raise
    except Exception as exc:
        log.warning("live pass failed: %s", type(exc).__name__)
        with suppress(Exception):
            await jobs.retry(jobs.INPUT, ticket, exc)
        return None, utc_naive_now(), type(exc).__name__
    completed = utc_naive_now()
    if receipt and usage:
        await record_usage(receipt, usage)
    return receipt, completed, fault


def _last_done(pulse: object) -> tuple[datetime | None, int | None]:
    """The last finished input of the previous process, so a restart does not hide it."""
    if not isinstance(pulse, dict):
        return None, None
    at, item = pulse.get("last_result_at"), pulse.get("last_item_id")
    if not isinstance(at, str) or type(item) is not int:
        return None, None
    try:
        return datetime.fromisoformat(at), item
    except ValueError:
        return None, None


async def run_live(ports: Ports, stop: asyncio.Event, heartbeat: Path, *, runtime: InboxRuntime) -> None:
    last_pulse: datetime | None = None
    last_result: datetime | None = None
    last_item_id: int | None = None
    room_status: str | None = None
    previous_fault: str | None = None
    checked_at: datetime | None = None
    control_change: str | None = None
    route_fault: str | None = None
    waiting_stop = asyncio.create_task(stop.wait())
    processing: set[asyncio.Task] = set()
    delivering = asyncio.Event()
    deliveries = [*start_deliveries(delivering, runtime.deliver_one),
                  asyncio.create_task(question_handoff.run_dispatcher_questions(delivering))]
    try:
        with suppress(Exception):
            last_result, last_item_id = _last_done(await studio.find(live_dispatcher.KIND, live_dispatcher.KEY))
        while True:
            fault: str | None = None
            finished = {job for job in processing if job.done()}
            processing.difference_update(finished)
            for job in finished:
                receipt, completed_at, failure = outcome_of(job)
                if failure:
                    fault, checked_at = failure, None
                elif receipt and (last_result is None or completed_at >= last_result):
                    last_result, last_item_id = completed_at, receipt.item_id
                    room_status = receipt.room_status or room_status
                    last_pulse = None
            if stop.is_set():
                break
            try:
                control = await live_dispatcher.read_control()
                if control.get("changed_at") != control_change:
                    control_change = control.get("changed_at")
                    checked_at, last_pulse = None, None
                cfg = await studio.find("inbox", "config")
                if not cfg or not cfg.get("enabled") or not cfg.get("fast_dispatch"):
                    route_fault, checked_at = "queue_disabled", None
                elif control.get("mode") == "paused":
                    route_fault, checked_at = OWNER_PAUSED, None
                elif fault is None and (checked_at is None or utc_naive_now() - checked_at >= PULSE_INTERVAL):
                    route_fault = await ports.queue.readiness_error()
                    checked_at = utc_naive_now()

                if route_fault and route_fault != OWNER_PAUSED:
                    for job in processing:
                        job.cancel()
                    await asyncio.gather(*processing, return_exceptions=True)
                    processing.clear()
                if route_fault:
                    delivering.clear()
                else:
                    delivering.set()
                fault = fault or route_fault
                if not fault:
                    for _ in range(PARALLEL - len(processing)):
                        if stop.is_set():
                            break
                        ticket = await jobs.reserve(jobs.INPUT)
                        if not ticket:
                            break
                        processing.add(asyncio.create_task(_handle(ports, ticket, process_event=runtime.process_event)))

                now = utc_naive_now()
                if fault != previous_fault or last_pulse is None or now - last_pulse >= PULSE_INTERVAL:
                    await _pulse(ports, last_result, last_item_id, room_status, fault)
                    last_pulse, previous_fault = now, fault
                    if fault in (None, OWNER_PAUSED):
                        await asyncio.to_thread(heartbeat.touch)
            except Exception as exc:
                log.warning("live dispatcher unavailable: %s", type(exc).__name__)
                with suppress(Exception):
                    await _pulse(ports, last_result, last_item_id, room_status, type(exc).__name__)
                last_pulse, checked_at, previous_fault = None, None, type(exc).__name__

            await asyncio.wait({waiting_stop, *processing}, timeout=POLL_S,
                               return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiting_stop.cancel()
        for job in (*processing, *deliveries):
            job.cancel()
        await asyncio.gather(waiting_stop, *processing, *deliveries, return_exceptions=True)
        with suppress(Exception):
            await _pulse(ports, last_result, last_item_id, room_status, "stopped")
