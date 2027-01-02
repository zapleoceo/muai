"""The PM role prepares the brief of a card. The document `office_pm` stays the source for the other readers."""
from __future__ import annotations

import logging
from typing import Any

from vera_shared.office import common_pool, pm_engine, pm_model_fit
from vera_shared.office.pm_estimates import MISSING_ESTIMATE
from vera_shared.redact_view import redact_view

from dashboard.console import office_pm, pm_first_pass, pm_research, pm_role
from dashboard.console.department import roles, routing, store
from dashboard.console.pm_brief import (
    EMPTY_BRIEF,
    brief,
    estimate_reply,
    fallback_estimate,
    order_terms,
    valid_estimate,
)
from dashboard.console.studio_team import state as st

SOURCE = "office"
BRIEF = "brief"
FAILURES = 6  # repeats in a row, about a quarter of an hour with the pauses of the engine
GONE = "ТЗ уже выдано или возвращено в очередь"
FAILED = "PM не смог подготовить ТЗ"
REFUSED = "ТЗ не принято"
EMPTY = f"{REFUSED}: {EMPTY_BRIEF}"
EMPTY_STOP = f"Не удалось 3 раза подряд: {EMPTY}"
RULES = "Ожидаются правила проекта и PM"
Row = dict[str, Any]
log = logging.getLogger(__name__)


async def intake() -> None:
    """Queued briefs become events of the department PM."""
    for found in await st.rows(office_pm.KIND, states=office_pm.ACTIVE):
        try:
            await _take(found["id"])
        except Exception as exc:  # one brief must not hold the others
            log.warning("Brief %s was not taken: %s", found["id"], type(exc).__name__)
    try:
        await office_pm.restore_estimates()
    except Exception as exc:  # the queue above must go on
        log.warning("Missing estimates were not restored: %s", type(exc).__name__)
    try:
        await office_pm.escalate_failed()
    except Exception as exc:  # the queue above must go on
        log.warning("Stopped briefs were not handed on: %s", type(exc).__name__)


async def _take(key: str) -> None:
    async with st.atomic():
        row = await st.require(office_pm.KIND, key)
        owner = row.get("department_owner", pm_engine.PM)
        if row["state"] not in office_pm.ACTIVE or owner != pm_engine.PM:
            return
        async with st._use() as db:
            if await office_pm.already_issued(db, row):
                return
        if row.get("until", "") > st.clock():
            return
        if row.get("engine"):
            await _follow(row)
            return
        if not pm_engine.takes_new():
            return
        # A returned brief has a new attempt number and must start a new event.
        event = await roles.enqueue(owner, SOURCE, BRIEF, f"{row['id']}:{row['attempts']}",
                                    {"task_id": row["id"]}, rank=row["priority"])
        if _brief_task(event) == key:
            await st.put(office_pm.KIND, key, dict(row, state="queued", engine=event["id"], department_owner=owner))


async def _follow(row: Row) -> None:
    """Show on the card what its event waits for. The engine may also end the event without asking the role."""
    event = await store.require(row["engine"])
    if _brief_task(event) != row["id"]:
        return
    if event["state"] in office_pm.ENDED:
        if event["state"] == "done" and row.get("estimate_pending"):
            await _give_back(row, MISSING_ESTIMATE)
            return
        # A stop by the owner is a decision: the record is closed with its reason and nobody is asked.
        if event["state"] == "cancelled" and not event.get("error"):
            await office_pm.close(row["id"], office_pm.STOPPED_REASON)
            return
        if (event.get("memo") or {}).get("estimate_only") and await _estimate_due(row):
            async with st._use() as db:
                await office_pm.issue(db, {**row, **_with_fallback(row)})
            return
        # The engine itself has given up, for example the Broker keeps failing.
        if event["state"] == "failed" and (ready := await _unprepared(row, FAILED)):
            try:
                async with st._use() as db, db.begin_nested():
                    await office_pm.issue(db, {**row, **ready}, unprepared=True)
                return
            except Exception as exc:  # the message to Duet and DOT is the last resort
                log.warning("Brief %s was not opened: %s", row["id"], type(exc).__name__)
        await office_pm.give_up(row["id"], event.get("error") or office_pm.STOPPED)
        return
    if (not row.get("estimate_pending") and office_pm.waits_quota(event) and event["waits"].startswith("Ждёт лимита подписки")
            and await _quota_to_pool(row, event)):
        return
    if office_pm.waits_quota(event) and not pm_engine.takes_new():
        await _give_back(row, event["waits"])
        await store.save({**event, "due": None})  # its next step sees that the brief is gone and ends it
        return
    error, waits = event.get("error"), event.get("waits")  # the next request for the quota shows the same wait
    reason = error or (event["trace"][-1]["message"] if event.get("due") else waits or "Готовится ТЗ PM")
    state = "retry" if error else "queued"
    if (row["state"], row["reason"]) != (state, reason):
        row = await st.put(office_pm.KIND, row["id"], dict(row, state=state, reason=reason))
        if reason == waits or row.get("quota_told"):
            await office_pm.show_reason(row)
        if reason == waits and not row.get("quota_told"):
            await office_pm.tell_quota(row)


async def _quota_to_pool(row: Row, event: Row) -> bool:
    """Trusted work of any project must not be held for one PM account."""
    if not (ready := await _unprepared(row, "PM недоступен по квоте")):
        return False
    if not (current := await store.current(event)) or not office_pm.waits_quota(current):
        return False
    if not await _live(current):
        return False
    async with st._use() as db:
        await office_pm.issue(db, {**row, **ready}, unprepared=True)
    await routing.record(current, "done", "result", "Поручение сохранено на доске до оценки PM",
                         due=None, error=None, waits=None, answer=MISSING_ESTIMATE)
    return True


async def _unprepared(row: Row, why: str) -> Row | None:
    """The owner's own words for a preparation card while PM still lacks an estimate.

    Do not invent implementation details or discard any part of the goal. An outside or device-specific order
    stays with its normal workflow when PM cannot prepare it."""
    if (not row.get("trusted") or not pm_engine.takes_new()
            or common_pool.device_closed(row["project"], row["title"], row["goal"])):
        return None
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return None
    return {**basis, "brief": f"Исходное доверенное поручение; {why}. "
                              "Уточни контекст, оцени сложность и выполни.\n"
                              + "\n".join(filter(None, (order_terms(row), redact_view(row["goal"])))),
            "complexity": "complex", "models": list(pm_model_fit.CLASSES["complex"]), "qa_required": True,
            "decision_reason": f"{why}; исходная доверенная задача.", "executor_model": None}


async def _give_back(row: Row, reason: str, ready: Row | None = None) -> None:
    """Return the brief to the queue before a new event can own it."""
    await st.put(office_pm.KIND, row["id"], {**row, **(ready or {}), "engine": None, "state": "retry",
                                             "reason": reason, "attempts": row["attempts"] + 1})


async def _stop(event: Row, row: Row) -> roles.Done | roles.Fail | None:
    """The same step keeps failing: the assignment becomes a card without a brief. If that fails too, show the reason."""
    if event.get("failures", 0) < FAILURES:
        return None
    if event["failures"] == FAILURES and (ready := await _unprepared(row, FAILED)):
        async def to_pool() -> None:
            if live := await _live(event):
                async with st._use() as db:
                    await office_pm.issue(db, {**live, **ready}, unprepared=True)

        return roles.Done(f"{FAILED}: {event['error']}. Исходное поручение.", to_pool)
    reason = f"Не удалось {event['failures']} раз подряд: {event['error']}"

    return _failed(event, reason)


def _failed(event: Row, reason: str, *, notification_only: bool = False) -> roles.Fail:
    async def effect() -> None:
        if row := await _live(event):
            await office_pm.give_up(row["id"], reason, notification_only=notification_only)

    return roles.Fail(reason, effect)


def _brief_task(event: Row) -> str | None:
    if (event.get("source") != SOURCE or event.get("kind") != BRIEF
            or event.get("agent") != pm_engine.PM or event.get("role") != pm_engine.PM):
        return None
    data = event.get("data")
    payload = data.get("payload") if isinstance(data, dict) else None
    task_id = payload.get("task_id") if isinstance(payload, dict) else None
    return task_id if isinstance(task_id, str) and task_id else None


async def stopped_after_empty_briefs(row: Row) -> bool:
    """Recognize the same terminal outcome on records saved before the explicit marker existed."""
    if (not row.get("engine") or row.get("trusted") or row.get("estimate_pending") or row.get("ci_event_id")
            or row.get("reason") != EMPTY_STOP):
        return False
    event = await store.find(row["engine"])
    return bool(event and _brief_task(event) == row["id"] and event["state"] == "failed"
                and event.get("error") == EMPTY_STOP and (event.get("memo") or {}).get("empty_briefs") == 2)


async def _live(event: Row) -> Row | None:
    """Return the brief only while this event owns it."""
    task_id = _brief_task(event)
    if not task_id or not event.get("id"):
        return None
    row = await st.find(office_pm.KIND, task_id)
    return row if (row and row["state"] in office_pm.ACTIVE and row.get("engine") == event["id"]
                   and row.get("department_owner", pm_engine.PM) == pm_engine.PM) else None


def _wait(event: Row, reason: str, ready: Row, seconds: int = 60) -> roles.Done | roles.Wait:
    """In drain a wait without an end returns the brief to the queue, a finished text included."""
    if pm_engine.takes_new():
        return roles.Wait(reason, seconds)

    async def effect() -> None:
        if row := await _live(event):
            await _give_back(row, reason, ready)

    return roles.Done(reason, effect)


async def _estimate_due(row: Row) -> bool:
    """Only the estimate of a saved brief is missing and the rules it was written by still hold."""
    policy, basis = await _basis(row["project"])
    return bool(policy.allowed and row.get("estimate_pending") and row.get("estimate_draft") and row.get("models")
                and all(row.get(k) == v for k, v in basis.items()))


def _with_fallback(row: Row, estimate: Row | None = None) -> Row:
    return {"brief": row["estimate_draft"], "work_estimate": estimate or fallback_estimate(row), "estimate_draft": None}


async def on_quota(event: Row, message: str) -> roles.Done | roles.Wait:
    if (event.get("memo") or {}).get("estimate_only") and (row := await _live(event)) and await _estimate_due(row):
        return _issue(event, _with_fallback(row))
    return _wait(event, message, {})


async def _basis(project: str) -> tuple[Any, Row]:
    policy = await office_pm._policy(project)
    return policy, {"policy": policy.receipt, **await office_pm._version()} if policy.allowed else {}


def _issue(event: Row, ready: Row) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if live := await _live(event):
                await office_pm.issue(db, {**live, **ready})

    return roles.Done(ready["brief"], effect)


async def prepare(event: Row) -> roles.Request | roles.Done | roles.Fail | roles.Wait:
    if not (row := await _live(event)) or not await pm_first_pass.room_preparation_current(row):
        return roles.Done(GONE)
    if stop := await _stop(event, row):
        return stop
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return _wait(event, RULES, {})
    if row.get("brief") and row.get("models") and all(row.get(k) == v for k, v in basis.items()):
        draft = None if valid_estimate(row.get("work_estimate")) else row["brief"]
        return _issue(event, {"brief": row["brief"], "estimate_draft": draft})
    related = await pm_research.research(row)
    if related is None:
        return _wait(event, "Подготовка приостановлена до повторной проверки карточки", {})
    if await _estimate_due(row):
        if (event.get("memo") or {}).get("estimate_only"):  # the one extra request has failed
            return _issue(event, _with_fallback(row))
        return pm_role.estimate_request(row, policy.prompt, basis)
    correction = event.get("correction")
    memo = event.get("memo") or {}
    empty = 0
    if correction == EMPTY and event.get("error") == EMPTY and memo.get("basis") == basis:
        empty = memo.get("empty_briefs", 0) + 1
    # First let the model recover a misplaced draft. Then rebuild from the original order.
    repair = correction and correction.startswith(REFUSED) and empty < 2
    previous = await store.last_answer(event["id"]) if repair else None
    request = pm_role.brief_request(row, policy.prompt, basis, correction, previous, related=related)
    if empty:
        request.memo["empty_briefs"] = empty
    return request


async def apply(event: Row, answer: roles.Answer) -> roles.Done | roles.Fail | roles.Again | roles.Wait:
    if not (row := await _live(event)):
        return roles.Done(GONE)
    if stop := await _stop(event, row):
        return stop
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return _wait(event, RULES, {})
    if basis != event["memo"]["basis"]:
        return roles.Again("Изменились правила проекта или инструкция PM")
    if event["memo"].get("estimate_only"):
        if not row.get("estimate_pending") or not row.get("estimate_draft"):
            return roles.Again("Подготовка изменилась")
        return _issue(event, _with_fallback(row, estimate_reply(answer.text)))
    try:
        ready = brief(row, answer.text)
    except (ValueError, TypeError) as exc:
        reason = f"{REFUSED}: {exc}"
        if (reason == EMPTY and event["memo"].get("empty_briefs") == 2 and not row["trusted"]
                and not row.get("estimate_pending") and not row.get("ci_event_id")):
            return _failed(event, EMPTY_STOP, notification_only=True)
        return roles.Again(reason)
    ready["estimate_draft"] = None if ready["work_estimate"] else ready["brief"]
    return _issue(event, {**basis, **ready})
