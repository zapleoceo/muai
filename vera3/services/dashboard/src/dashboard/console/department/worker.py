"""Advance durable events. Reserve a turn or action before I/O and record each receipt."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from dashboard.console import studio_broker
from dashboard.console.department import (
    decision,
    documents,
    economy,
    factories,
    listener,
    mcp,
    routing,
)
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
REPAIRS = 2  # per event: a rejected reply has executed nothing, so asking again is safe
BROKER_ERRORS = {"quota_exhausted": "Лимит подписки этой модели исчерпан. Выберите агенту другую модель или дождитесь сброса"}
ACTIVE = ("queued", "sending", "running", "executing")


async def _current(row: st.Row) -> st.Row | None:
    other = await st.require(routing.EVENT, row["id"])
    if (other["state"], other["jobs"], len(other["trace"])) == (row["state"], row["jobs"], len(row["trace"])):
        return other
    return None


async def _send(row: st.Row) -> None:
    async with st.atomic():
        if not await _current(row):
            return
        row = await routing.record(row, "sending", "agent", "Передача запроса Брокеру")
    job = await decision.submit(row)
    async with st.atomic():
        if await _current(row):
            await routing.record(row, "running", "agent", f"Запрос №{job}", jobs=[*row["jobs"], job],
                                 started_at=row.get("started_at") or st.clock())


async def _call(action: st.Row, ticket: str, grants: st.Row) -> tuple[st.Row, str]:
    """A failed read becomes a result for the agent. A failed write or refused access stops the event."""
    try:
        result = await mcp.call(action["tool"], action["args"], ticket,
                                document_ids=grants["documents"], allowed=grants["tools"])
    except HTTPException as exc:
        if factories.is_write(action["tool"]) or exc.status_code in (403, 409):
            raise
        return {"error": str(exc.detail), "status": "failed"}, "не выполнено"
    return {"result": result, "status": "done"}, "выполнено"


async def _prefetch(row: st.Row) -> None:
    """Economy mode: the server runs the granted reads before the first model turn."""
    async with st.atomic():
        if not await _current(row):
            return
        grants = await decision.permissions(row)
        actions = economy.reads(grants.get("prefetch") or [], grants)
        row = await routing.record(row, "executing", "tool",
                                   f"Сервер собирает данные без модели · {len(actions)}", prefetched=True)
    await _execute(row, actions, prefetch=True)


async def _compare(row: st.Row) -> None:
    """Unchanged data finishes the run without a model call or a limit slot."""
    grants = await decision.permissions(row)
    digest = economy.fingerprint(row, await documents.context(grants["documents"]))
    last = await st.find(economy.MEMO, economy.memo_key(row))
    if last and last["digest"] == digest:
        await routing.record(row, "done", "result", "Без изменений · модель не вызывалась",
                             answer=economy.UNCHANGED, unchanged=True, same_as=last["event"],
                             fingerprint=digest)
        return
    await routing.record(row, "queued", "agent", "Данные собраны сервером, нужен один запрос к модели",
                         fingerprint=digest)


async def _execute(row: st.Row, actions: list[st.Row], *, prefetch: bool = False) -> None:
    for action in actions:
        async with st.atomic():
            if not await _current(row):
                return
            grants = await decision.permissions(row)
            receipt = {**action, "status": "executing", **({"prefetch": True} if prefetch else {})}
            ticket = str(uuid5(NAMESPACE_URL, f"tool:{row['id']}:{len(row['actions'])}"))
            row = await routing.record(row, "executing", "tool", action["tool"],
                                       actions=[*row["actions"], receipt])
        outcome, note = await _call(action, ticket, grants)
        async with st.atomic():
            if not await _current(row):
                return
            receipt = {**receipt, **outcome}
            row = await routing.record(row, "executing", "tool", f"{action['tool']} · {note}",
                                       actions=[*row["actions"][:-1], receipt])
    async with st.atomic():
        if not (current := await _current(row)):
            return
        if prefetch:
            await _compare(current)
        else:
            await routing.record(current, "queued", "agent", "Результаты инструментов подготовлены для агента")


async def _poll(row: st.Row) -> None:
    result = await studio_broker.job_detail(row["jobs"][-1])
    if result.get("status") in ("cancelled", "error", "failed"):
        code = result.get("error_code")
        raise HTTPException(409, BROKER_ERRORS.get(code) or "Брокер не завершил запрос" + (f" ({code})" if code else ""))
    if result.get("status") != "done":
        return
    async with st.atomic():
        if not await _current(row):
            return
        if result.get("agent") and result["agent"] != row["agent"]:
            raise HTTPException(409, "Ответ Брокера получен от другого агента")
        grants = await decision.permissions(row)
        try:
            reply = decision.parse(result.get("text") or "")
            actions = decision.validate_actions(reply, grants, row)
        except HTTPException as exc:
            repairs = row.get("repairs", 0)
            if exc.status_code != 422 or repairs >= REPAIRS:
                raise
            await routing.record(row, "queued", "agent", f"Ответ не принят, повторный запрос. {exc.detail}",
                                 repairs=repairs + 1, correction=str(exc.detail))
            return
        row = {**row, "correction": None}
        if not actions:
            if thread := decision.memory_key(row):
                await st.put("dep_memory", thread, {"at": st.clock(), "answer": reply.answer})
            if row.get("fingerprint"):
                # Only a finished model answer makes the data "seen"; a failed run is asked again.
                await st.put(economy.MEMO, economy.memo_key(row),
                             {"at": st.clock(), "digest": row["fingerprint"], "event": row["id"]})
            await routing.record(row, "done", "result", "Обработка завершена", answer=reply.answer)
            return
        extra: st.Row = {}
        if row.get("economy"):
            if row.get("rounds", 0) >= economy.ROUNDS:
                raise HTTPException(409, economy.EXHAUSTED)
            extra["rounds"] = row.get("rounds", 0) + 1
        row = await routing.record(row, "executing", "agent",
                                   "Выбрано действий · " + str(len(actions)), **extra)
    await _execute(row, actions)


async def _fail(key: str, message: str) -> None:
    async with st.atomic():
        current = await st.require(routing.EVENT, key)
        if current["state"] not in ACTIVE:
            return
        for a in current["actions"]:
            if a["status"] == "executing":
                a["status"] = "unconfirmed"
        await routing.record(current, "failed", "error", message, error=message)


async def _step(row: st.Row) -> None:
    if row["state"] == "queued":
        await (_prefetch(row) if row.get("economy") and not row.get("prefetched") else _send(row))
    elif row["state"] == "running":
        await _poll(row)
    elif datetime.now(UTC) - datetime.fromisoformat(row["at"]) > timedelta(minutes=3):
        await _fail(row["id"], "После прерывания нет подтверждения операции. Проверьте журнал и источник")


async def tick(*, schedule: bool) -> None:
    if schedule:
        await routing.due(st.clock())
    available = listener.events()
    try:
        async with st.atomic():
            pairs = {(d["source"], d["kind"]) for d in await st.rows(routing.DUTY)
                     if d["enabled"] and d["kind"] in available.get(d["source"], [])}
            if pairs:
                await listener.poll(pairs, routing.accept)
    except Exception as exc:
        log.warning("Department listener: %s", type(exc).__name__)
    # Finish one exchange before the next event of the same conversation reads its memory.
    rows = sorted(await st.rows(routing.EVENT, states=ACTIVE), key=lambda r: r["created"])
    ready = {}
    for row in rows:
        ready.setdefault(decision.memory_key(row) or row["id"], row)
    agents: dict[str, list[st.Row]] = {}
    for row in ready.values():
        agents.setdefault(row["agent"], []).append(row)
    await asyncio.gather(*(_advance(batch) for batch in agents.values()))


async def _advance(batch: list[st.Row]) -> None:
    for row in batch:
        try:
            await _step(row)
        except Exception as exc:
            # A transient poll failure cannot have caused a side effect. The next tick can poll again.
            current = await st.require(routing.EVENT, row["id"])
            if current["state"] == "running" and isinstance(exc, HTTPException) and exc.status_code >= 500:
                continue
            await _fail(row["id"], str(exc.detail) if isinstance(exc, HTTPException)
                        else "Ошибка обработки. Проверьте журнал и состояние операции")
