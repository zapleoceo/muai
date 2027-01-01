"""Durable tool actions: resume reads without replaying uncertain writes."""
from __future__ import annotations

from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from dashboard.console.department import (
    decision,
    documents,
    economy,
    factories,
    mcp,
    routing,
    store,
)
from dashboard.console.studio_team import state as st


def planned(row: st.Row) -> datetime:
    """The moment the event stands for. A late start or a repeat of the step does not move it."""
    at = row["data"]["payload"].get("scheduled_at") if row["source"] == "schedule" else None
    return datetime.fromisoformat(at or row["created"])


async def call(row: st.Row, action: st.Row, ticket: str, grants: st.Row) -> tuple[st.Row, str]:
    """A failed read becomes a result for the agent. A failed write or refused access stops the event."""
    if row.get("dry_run") and factories.is_write(action["tool"]):
        return {"result": {"dry_run": True, "executed": False}, "status": "done"}, "пропущено, сухая проба"
    try:
        result = await mcp.call(action["tool"], action["args"], ticket,
                                document_ids=grants["documents"], allowed=grants["tools"],
                                scheduled_at=planned(row))
    except HTTPException as exc:
        if factories.is_write(action["tool"]) or exc.status_code in (403, 409):
            raise
        return {"error": str(exc.detail), "status": "failed"}, "не выполнено"
    return {"result": result, "status": "done"}, "выполнено"


async def prefetch(row: st.Row) -> None:
    """Economy mode: the server runs the granted reads before the first model turn."""
    async with st.atomic():
        if not await store.current(row):
            return
        grants = await decision.permissions(row)
        actions = economy.reads(grants.get("prefetch") or [], grants)
        row = await routing.record(row, "executing", "tool",
                                   f"Сервер собирает данные без модели · {len(actions)}", prefetched=True, pending_actions=actions)
    await execute(row, actions, prefetch=True)


async def compare(row: st.Row) -> None:
    """Unchanged data finishes the run without a model call."""
    grants = await decision.permissions(row)
    digest = economy.fingerprint(row, await documents.context(grants["documents"]))
    last = await store.prefetched(economy.memo_key(row))
    if last and last[0] == digest:
        await routing.record(row, "done", "result", "Без изменений · модель не вызывалась",
                             answer=economy.UNCHANGED, unchanged=True, same_as=last[1],
                             fingerprint=digest)
        return
    await routing.record(row, "queued", "agent", "Данные собраны сервером, передаём данные модели",
                         fingerprint=digest)


async def execute(row: st.Row, actions: list[st.Row], *, prefetch: bool = False) -> None:
    for index, action in enumerate(actions):
        async with st.atomic():
            if not await store.current(row):
                return
            grants = await decision.permissions(row)
            receipt = {**action, "status": "executing", **({"prefetch": True} if prefetch else {})}
            ticket = str(uuid5(NAMESPACE_URL, f"tool:{row['id']}:{len(row['actions'])}"))
            row = await routing.record(row, "executing", "tool", action["tool"],
                                       actions=[*row["actions"], receipt], pending_actions=actions[index:])
        outcome, note = await call(row, action, ticket, grants)
        async with st.atomic():
            if not await store.current(row):
                return
            receipt = {**receipt, **outcome}
            row = await routing.record(row, "executing", "tool", f"{action['tool']} · {note}",
                                       actions=[*row["actions"][:-1], receipt], pending_actions=actions[index + 1:])
    async with st.atomic():
        if not (current := await store.current(row)):
            return
        if prefetch:
            await compare(current)
        else:
            await routing.record(current, "queued", "agent", "Результаты инструментов подготовлены для агента")


async def resume(row: st.Row) -> bool:
    last = row["actions"][-1] if row["actions"] else None
    prefetch = bool(last.get("prefetch") if last else row.get("prefetched"))
    if last and last["status"] == "executing" and not factories.is_write(last["tool"]):
        async with st.atomic():
            if not (row := await store.current(row)):
                return True
            pending = row.get("pending_actions") or [{"tool": last["tool"], "args": last.get("args", {})}]
            row = await routing.record(row, "executing", "tool", "Прерванное чтение повторяется",
                                       actions=row["actions"][:-1])
        await execute(row, pending, prefetch=prefetch)
    elif last and last["status"] == "executing":
        return False
    elif row.get("pending_actions"):
        await execute(row, row["pending_actions"], prefetch=prefetch)
    else:
        async with st.atomic():
            if row := await store.current(row):
                if prefetch:
                    await compare(row)
                else:
                    await routing.record(row, "queued", "agent", "Результаты инструментов подготовлены для агента")
    return True
