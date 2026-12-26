"""The PM role prepares the brief of a card. The document `office_pm` stays the source for the other readers."""
from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from vera_shared.office import common_pool, pm_engine, pm_models
from vera_shared.redact_view import redact_view

from dashboard.console import office_pm, pm_role
from dashboard.console.department import roles, routing, store
from dashboard.console.pm_brief import brief, old_pm_finishes, order_terms
from dashboard.console.studio_team import state as st

SOURCE = "office"
BRIEF = "brief"
RETRY = 15
FAILURES = 6  # repeats in a row, about a quarter of an hour with the pauses of the engine
GONE = "ТЗ уже выдано или передано прежней очереди"
FAILED = "PM не смог подготовить ТЗ"
REFUSED = "ТЗ не принято"
RULES = "Ожидаются правила проекта и PM"
Row = dict[str, Any]
log = logging.getLogger(__name__)


async def intake() -> None:
    """Queued cards become events of the engine. A turn that the old PM has started stays with it."""
    for found in await st.rows(office_pm.KIND, states=office_pm.ACTIVE):
        try:
            await _take(found["id"])
        except Exception as exc:  # one brief must not hold the others
            log.warning("Brief %s was not taken: %s", found["id"], type(exc).__name__)


async def _take(key: str) -> None:
    async with st.atomic():
        row = await st.require(office_pm.KIND, key)
        if row["state"] not in office_pm.ACTIVE:
            return
        async with st._use() as db:
            if await office_pm.already_issued(db, row):
                return
        if old_pm_finishes(row) or row.get("until", "") > st.clock():
            return
        if row.get("engine"):
            await _follow(row)
            return
        if not pm_engine.takes_new():
            return
        # `attempts` grows with every claim of the old PM, so a brief that comes back gets a new event.
        event = await roles.enqueue(pm_engine.PM, SOURCE, BRIEF, f"{row['id']}:{row['attempts']}",
                                    {"task_id": row["id"]}, rank=row["priority"])
        await st.put(office_pm.KIND, row["id"], dict(row, state="queued", engine=event["id"]))


async def _follow(row: Row) -> None:
    """Show on the card what its event waits for. The engine may also end the event without asking the role."""
    event = await store.require(row["engine"])
    if event["state"] in office_pm.ENDED:
        # The engine itself has given up, for example the Broker keeps failing. A stop by the owner is a decision.
        if event["state"] == "failed" and (ready := await _unprepared(row, FAILED)):
            try:
                async with st._use() as db, db.begin_nested():
                    await office_pm.issue(db, {**row, **ready}, unprepared=True)
                return
            except Exception as exc:  # the message to Duet and DOT is the last resort
                log.warning("Brief %s was not opened: %s", row["id"], type(exc).__name__)
        await office_pm.give_up(row["id"], event.get("error") or "Обработка остановлена")
        return
    if (office_pm.waits_quota(event) and event["waits"].startswith("Ждёт лимита подписки")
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
    await routing.record(current, "done", "result", "Поручение передано в общий пул без ожидания квоты PM",
                         due=None, error=None, waits=None, answer="Исходное поручение, ОТК обязателен.")
    return True


async def _unprepared(row: Row, why: str) -> Row | None:
    """The card without a brief: the owner's own words. None: it must not go to the common pool, because the text
    came from outsiders or names a device, the engine takes nothing new or PM is barred in the project.

    Do not invent implementation details or discard any part of the goal. Without the PM's assessment, select
    the conservative tier and QA."""
    if (not row.get("trusted") or not pm_engine.takes_new()
            or common_pool.device_closed(row["project"], row["title"], row["goal"])):
        return None
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return None
    return {**basis, "brief": f"Исходное доверенное поручение; {why}. "
                              "Уточни контекст, оцени сложность, выполни с обязательным ОТК.\n"
                              + "\n".join(filter(None, (order_terms(row), redact_view(row["goal"])))),
            "complexity": "complex", "models": list(pm_models.CLASSES["complex"]), "qa_required": True,
            "decision_reason": f"{why}; исходная доверенная задача, независимая проверка.", "executor_model": None}


async def _give_back(row: Row, reason: str, ready: Row | None = None) -> None:
    """The brief returns to the queue, a new event or the old PM takes it."""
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

        return roles.Done(f"{FAILED}: {event['error']}. Исходное поручение, ОТК обязателен.", to_pool)
    reason = f"Не удалось {event['failures']} раз подряд: {event['error']}"

    async def effect() -> None:
        if row := await _live(event):
            await office_pm.give_up(row["id"], reason)

    return roles.Fail(reason, effect)


async def _live(event: Row) -> Row | None:
    """The brief while this very event owns it. The old PM clears `engine` when it takes the brief."""
    row = await st.find(office_pm.KIND, event["data"]["payload"]["task_id"])
    return row if row and row["state"] in office_pm.ACTIVE and row.get("engine") == event["id"] else None


def _wait(event: Row, reason: str, ready: Row, seconds: int = 60) -> roles.Done | roles.Wait:
    """In drain a wait without an end returns the brief to the queue, a finished text included."""
    if pm_engine.takes_new():
        return roles.Wait(reason, seconds)

    async def effect() -> None:
        if row := await _live(event):
            await _give_back(row, reason, ready)

    return roles.Done(reason, effect)


async def on_quota(event: Row, message: str) -> roles.Done | roles.Wait:
    return _wait(event, message, {})


async def _basis(project: str) -> tuple[Any, Row]:
    policy = await office_pm._policy(project)
    return policy, {"policy": policy.receipt, **await office_pm._version()} if policy.allowed else {}


async def _issue(event: Row, row: Row, ready: Row) -> roles.Done | roles.Wait:
    lacking: Counter = Counter()
    row = {**row, **ready}  # the choice needs the families of the new brief, as `issue` will
    async with st._use() as db:
        if not await office_pm.executor(db, row, lacking):
            return _wait(event, office_pm.waiting_reason(row, lacking), ready, RETRY)

    async def effect() -> None:
        async with st._use() as db:
            if live := await _live(event):
                await office_pm.issue(db, {**live, **ready})

    return roles.Done(ready["brief"], effect)


async def prepare(event: Row) -> roles.Request | roles.Done | roles.Fail | roles.Wait:
    if not (row := await _live(event)):
        return roles.Done(GONE)
    if stop := await _stop(event, row):
        return stop
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return _wait(event, RULES, {})
    if row.get("brief") and row.get("models") and all(row.get(k) == v for k, v in basis.items()):
        return await _issue(event, row, {"brief": row["brief"]})  # the old PM wrote it, no model call
    correction = event.get("correction")
    previous = await store.last_answer(event["id"]) if correction and correction.startswith(REFUSED) else None
    return pm_role.brief_request(row, policy.prompt, basis, correction, previous)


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
    try:
        ready = brief(row, answer.text)
    except (ValueError, TypeError) as exc:
        return roles.Again(f"{REFUSED}: {exc}")
    return await _issue(event, row, {**basis, **ready})
