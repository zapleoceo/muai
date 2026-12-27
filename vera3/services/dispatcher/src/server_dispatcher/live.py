"""Live processing through the existing inbox-job lease and atomic receipt."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

from dashboard.console.inbox import rapid
from dashboard.console.studio_team import state as studio
from vera_shared.inbox import addressing, doubts, live_dispatcher, receipt_text, repo
from vera_shared.inbox import job_lease as jobs
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.policy import QUESTION, load_policy, resolve_project
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.inbox.routing import HANDOVER, JIRA_ONLY, PRIVATE_PROJECT, SKIP
from vera_shared.office import decision_kind, question_handoff
from vera_shared.office.fitness import ROLE_LABELS
from vera_shared.timeutil import utc_naive_now

from server_dispatcher import jira
from server_dispatcher.accounting import outcome_of, record_usage
from server_dispatcher.decide import Decision, Ports, decide
from server_dispatcher.delivery_loop import start_deliveries
from server_dispatcher.trace import SLA_MS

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


async def _process(ticket: Row, agent: rapid.DecisionAgent) -> rapid.DispatcherReceipt | None:
    work = asyncio.create_task(rapid.process_event(ticket, agent=agent, target_s=TARGET_S))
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


def _own_result(decision: Decision) -> str:
    """The outcome of an input that the dispatcher finishes itself. Empty means that an Office task is needed."""
    verdict = decision.verdict
    if verdict is None or verdict.needs_executor is True:
        return ""
    if decision.reaction == "reply_needed":
        return receipt_text.outcome(verdict.result or verdict.summary or verdict.reason)
    if (decision.reaction != "assign" or verdict.needs_executor is not False
            or (verdict.task or {}).get("type") in HANDOVER):
        return ""
    return receipt_text.outcome(verdict.result)


def _route(decision: Decision) -> Row:
    reaction, verdict = decision.reaction, decision.verdict
    linked, outcome, own = None, "", False
    if reaction == "needs_owner":
        route = "memory"
    elif (decision.project == "itstep" and decision.project_confirmed
          or decision.project in JIRA_ONLY and reaction == "security_alert"):
        # A threat stays a threat when the project is only a guess: the owner gets the alarm, not a question.
        route = "work"
    elif decision.project == "itstep" and reaction in ("assign", "reply_needed", "to_finance"):
        route, reaction = "memory", "needs_owner"
    elif reaction == "assign":
        if decision.linked_task:
            route, linked = "linked", decision.linked_task
        elif verdict and verdict.same_task_id:
            route, reaction = "memory", "needs_owner"
        elif outcome := _own_result(decision):
            # No second reader is needed: the receipt keeps the result, nothing goes to the Office.
            # An answer that the owner still has to send keeps the input waiting.
            route, own = "memory", True
            reaction = "reply_needed" if verdict and verdict.needs_reply else "no_action"
        else:
            proposed = (verdict.task or {}).get("type") if verdict else None
            route = proposed if proposed in ROLE_LABELS else "ops"
    elif reaction == "reply_needed" and (outcome := _own_result(decision)):
        route = "memory"
    else:
        route = {"reply_needed": "reply", "spam": "noise", "security_alert": "ops",
                 "to_finance": "finance"}.get(reaction, "memory")
        if route in SKIP and verdict:
            outcome = receipt_text.outcome(verdict.reason)
    question = None
    if reaction == "needs_owner":
        question = (QUESTION if decision.decided_by in {"rule:unknown_project", "rule:project_conflict"}
                    else receipt_text.brief(verdict.question if verdict else None)
                    or "Как поступить с этим сообщением?")
    brief = receipt_text.brief((verdict.task or {}).get("title")) if verdict and reaction == "assign" else ""
    # Only a sure verdict that asks names the kind. A question of the code or of an unsure model has none.
    matter = (verdict.matter if verdict and question and verdict.reaction == "needs_owner"
              and decision.decided_by.startswith("queue:") else None)
    return {"question": question, "matter": matter, "owner_decision": decision_kind.for_owner([matter]),
            "brief": brief, "outcome": outcome, "policy": decision.policy.receipt if decision.policy else None,
            "route": route, "own": own, "linked": linked, "review": reaction == "needs_owner", "save": reaction != "spam",
            "project": decision.project, "owner_context": verdict.summary if verdict and question else None,
            "_dispatcher": {"item_id": decision.item_id, "by": decision.decided_by,
                            "confidence": verdict.confidence if verdict else None,
                            "reaction": reaction, "attempts": decision.attempts,
                            "served_model": decision.served_model,
                            # An unsure model does not wake the owner, DOT and Duet look first.
                            # What needs no action is not urgent, whatever the text shouts.
                            "urgent": bool(verdict and verdict.urgent and decision.decided_by not in jira.UNSURE
                                           and verdict.reaction not in ("spam", "no_action", "expected")),
                            "agent_instruction": bool(verdict and verdict.agent_instruction)}}


def _route_unplaced(decision: Decision) -> Row:
    """No project is known. What needs nobody is closed, a payment goes to finance, the rest needs a department."""
    result = _route(decision)
    # The rules were borrowed, so the receipt must not name their project.
    for key in ("project", "policy"):
        result.pop(key)
    result["own"] = False
    if result["route"] in ("memory", "noise") and not result["review"] or decision.reaction == "to_finance":
        return result
    result.update(route="memory", linked=None, review=True)
    named = inbox_project_key(decision.verdict.project) if decision.verdict else None
    if named in JIRA_ONLY:
        result["project"] = named
        if decision.reaction == "security_alert":
            result.update(route="work", review=False)
    return result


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


async def decide_row(ports: Ports, ticket: Row, row: Row, budget: float) -> tuple[Row, Decision | None]:
    """The only triage of an input. This service and the fallback in the Pult call the same function."""
    if waiting := doubts.still_waiting(ticket, row):
        return waiting, None
    async with asyncio.timeout(budget):
        item = await repo.get("event", str(row["id"]))
        if item is None:
            raise LookupError("inbox_item_missing")
        choice = row.get("_project_choice") or await resolve_project(row)
        unplaced = bool(choice.question and row.get("_unplaced"))
        if choice.question and not unplaced:
            return {"route": "memory", "review": True, "save": True, "question": choice.question,
                    "project": choice.project, "evidence": choice.evidence}, None
        guessed = jira.guessed(choice)
        if guessed:
            row["_unplaced"] = True
        project = PRIVATE_PROJECT if unplaced else choice.project
        policy = (None if unplaced else row.get("_policy")) or await load_policy(project, "dispatcher")
        answer = row.get("owner_answer")
        # A new lease is a new attempt. With the key of an earlier one the Broker returns its old answer, or 409.
        prefix = f"d1-live-{ticket['fence']}"
        extra = {}
        if example := row.get("_related_example"):
            extra["related_example"] = example
        if agent := row.get("answer_agent"):
            extra["answer_agent"] = agent
        decision = await decide(item, ports, idem_prefix=prefix, live=True, project=project, unplaced=unplaced or guessed,
                                policy=policy, owner_answer=answer, renew_budget=bool(row.get("_renew_budget")), **extra)
    result = {**(_route_unplaced if unplaced or guessed else _route)(decision), "evidence": choice.evidence}
    result = jira.apply(result, row, choice, decision)
    result = doubts.settle(
        result, row, decision.verdict, decision.second,
        confirmed=choice.reason == "verified", waits=ticket.get("triage_waits", 0))
    return await addressing.apply(result, row, waits=ticket.get("triage_waits", 0)), decision


async def _handle(ports: Ports, ticket: Row) -> tuple[rapid.DispatcherReceipt | None, datetime, str | None]:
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
            receipt = await _process(ticket, agent)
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


async def run_live(ports: Ports, stop: asyncio.Event, heartbeat: Path) -> None:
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
    deliveries = [*start_deliveries(delivering), asyncio.create_task(question_handoff.run_dispatcher_questions(delivering))]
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
                        processing.add(asyncio.create_task(_handle(ports, ticket)))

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
