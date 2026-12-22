"""The PM role prepares the brief of a card. The document `office_pm` stays the source for the other readers."""
from __future__ import annotations

from typing import Any

from vera_shared.office import pm_engine

from dashboard.console import office_pm, pm_role
from dashboard.console.department import roles
from dashboard.console.pm_brief import brief, old_pm_finishes
from dashboard.console.studio_team import state as st

SOURCE = "office"
BRIEF = "brief"
RETRY = 15
Row = dict[str, Any]


async def intake() -> None:
    """Queued cards become events of the engine. A turn that the old PM has started stays with it."""
    for found in await st.rows(office_pm.KIND, states=office_pm.ACTIVE):
        async with st.atomic():
            row = await st.require(office_pm.KIND, found["id"])
            if (row.get("engine") or row["state"] not in office_pm.ACTIVE or old_pm_finishes(row)
                    or row.get("until", "") > st.clock()):
                continue
            await st.put(office_pm.KIND, row["id"], dict(row, state="queued", engine=True))
            await roles.enqueue(pm_engine.PM, SOURCE, BRIEF, row["id"], {"task_id": row["id"]},
                                rank=row["priority"])


async def _live(event: Row) -> Row | None:
    row = await st.find(office_pm.KIND, event["data"]["payload"]["task_id"])
    return row if row and row["state"] in office_pm.ACTIVE else None


async def _basis(project: str) -> tuple[Any, Row]:
    policy = await office_pm._policy(project)
    return policy, {"policy": policy.receipt, **await office_pm._version()} if policy.allowed else {}


async def _issue(row: Row, ready: Row) -> roles.Done | roles.Wait:
    async with st._use() as db:
        if not await office_pm.executor(db, row):
            return roles.Wait(office_pm.waiting_reason(row), RETRY)

    async def effect() -> None:
        async with st._use() as db:
            live = await st.require(office_pm.KIND, row["id"])
            if live["state"] in office_pm.ACTIVE:
                await office_pm.issue(db, {**live, **ready})

    return roles.Done(ready["brief"], effect)


async def prepare(event: Row) -> roles.Request | roles.Done | roles.Wait:
    if not (row := await _live(event)):
        return roles.Done("ТЗ уже выдано")
    if old_pm_finishes(row):
        return roles.Wait("ТЗ завершает прежняя очередь PM", RETRY)
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return roles.Wait("Ожидаются правила проекта и PM")
    if row.get("brief") and row.get("models") and all(row.get(k) == v for k, v in basis.items()):
        return await _issue(row, {"brief": row["brief"]})  # the old PM wrote it, no model call
    async with st._use() as db:
        related = await office_pm.related(db, row)
    return pm_role.brief_request(row, policy.prompt, basis, related)


async def apply(event: Row, answer: roles.Answer) -> roles.Done | roles.Again | roles.Wait:
    if not (row := await _live(event)):
        return roles.Done("ТЗ уже выдано")
    policy, basis = await _basis(row["project"])
    if not policy.allowed:
        return roles.Wait("Ожидаются правила проекта и PM")
    if basis != event["memo"]["basis"]:
        return roles.Again("Изменились правила проекта или инструкция PM")
    try:
        ready = brief(row, answer.text)
    except (ValueError, TypeError) as exc:
        return roles.Again(f"ТЗ не принято: {exc}")
    return await _issue(row, {**basis, **ready})
