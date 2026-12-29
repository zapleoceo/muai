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
    role_worker,
    routing,
    sending,
    store,
)
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
REPAIRS = sending.REPAIRS  # a rejected reply has executed nothing, so asking again is safe
BROKER_ERRORS = {"quota_exhausted": "Лимит подписки этой модели исчерпан. Выберите агенту другую модель или дождитесь сброса"}
# The model process died or never started. There was no answer, so no action was chosen.
CRASHED = ("cli_error", "sandbox_unavailable")
ACTIVE = ("queued", "sending", "running", "executing")


async def _send(row: st.Row) -> None:
    row, call = await sending.reserve(row)
    try:
        await sending.deliver(call, lambda: decision.submit(row, call))
    except studio_broker.BrokerError as exc:
        if exc.status != 429 or not await _next_model(row):
            raise


async def _next_model(row: st.Row) -> bool:
    plan = row.get("plan") or {}
    models = plan.get("models", [])
    if len(models) < 2:
        return False
    async with st.atomic():
        if current := await store.current(row):
            await routing.record(current, "queued", "agent", "Квота модели исчерпана",
                                 plan={**plan, "models": models[1:]})
    return True


def planned(row: st.Row) -> datetime:
    """The moment the event stands for. A late start or a repeat of the step does not move it."""
    at = row["data"]["payload"].get("scheduled_at") if row["source"] == "schedule" else None
    return datetime.fromisoformat(at or row["created"])


async def _call(row: st.Row, action: st.Row, ticket: str, grants: st.Row) -> tuple[st.Row, str]:
    """A failed read becomes a result for the agent. A failed write or refused access stops the event."""
    try:
        result = await mcp.call(action["tool"], action["args"], ticket,
                                document_ids=grants["documents"], allowed=grants["tools"],
                                scheduled_at=planned(row))
    except HTTPException as exc:
        if factories.is_write(action["tool"]) or exc.status_code in (403, 409):
            raise
        return {"error": str(exc.detail), "status": "failed"}, "не выполнено"
    return {"result": result, "status": "done"}, "выполнено"


async def _prefetch(row: st.Row) -> None:
    """Economy mode: the server runs the granted reads before the first model turn."""
    async with st.atomic():
        if not await store.current(row):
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
    last = await store.prefetched(economy.memo_key(row))
    if last and last[0] == digest:
        await routing.record(row, "done", "result", "Без изменений · модель не вызывалась",
                             answer=economy.UNCHANGED, unchanged=True, same_as=last[1],
                             fingerprint=digest)
        return
    await routing.record(row, "queued", "agent", "Данные собраны сервером, нужен один запрос к модели",
                         fingerprint=digest)


async def _execute(row: st.Row, actions: list[st.Row], *, prefetch: bool = False) -> None:
    for action in actions:
        async with st.atomic():
            if not await store.current(row):
                return
            grants = await decision.permissions(row)
            receipt = {**action, "status": "executing", **({"prefetch": True} if prefetch else {})}
            ticket = str(uuid5(NAMESPACE_URL, f"tool:{row['id']}:{len(row['actions'])}"))
            row = await routing.record(row, "executing", "tool", action["tool"],
                                       actions=[*row["actions"], receipt])
        outcome, note = await _call(row, action, ticket, grants)
        async with st.atomic():
            if not await store.current(row):
                return
            receipt = {**receipt, **outcome}
            row = await routing.record(row, "executing", "tool", f"{action['tool']} · {note}",
                                       actions=[*row["actions"][:-1], receipt])
    async with st.atomic():
        if not (current := await store.current(row)):
            return
        if prefetch:
            await _compare(current)
        else:
            await routing.record(current, "queued", "agent", "Результаты инструментов подготовлены для агента")


async def _again(row: st.Row, code: str) -> bool:
    """The same turn once more after a pause. False when the repeats are used up."""
    async with st.atomic():
        if not (row := await store.current(row)):
            return True
        broken = row.get("broken", 0) + 1
        if broken > REPAIRS:
            return False
        await routing.record(row, "queued", "agent", f"Брокер не завершил запрос ({code}). Ход повторится",
                             broken=broken, due=sending.after(sending.PAUSE))
    return True


async def _poll(row: st.Row) -> None:
    result = await studio_broker.job_detail(row["jobs"][-1])
    if result.get("status") in ("cancelled", "error", "failed"):
        closed = await sending.close(row, "error", result)
        if closed and result.get("error_code") == "quota_exhausted" and await _next_model(closed):
            return
        code = result.get("error_code")
        if result["status"] != "cancelled" and code in CRASHED and await _again(row, code):
            return
        raise HTTPException(409, BROKER_ERRORS.get(code) or "Брокер не завершил запрос" + (f" ({code})" if code else ""))
    if result.get("status") != "done" or not (row := await sending.close(row, "done", result)):
        return
    async with st.atomic():
        if not await store.current(row):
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
                await store.remember(thread, reply.answer)
            if row.get("fingerprint"):
                # Only a finished model answer makes the data "seen"; a failed run is asked again.
                await store.save_prefetched(economy.memo_key(row), row["fingerprint"], row["id"])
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
        current = await store.require(key)
        if current["state"] not in ACTIVE:
            return
        for a in current["actions"]:
            if a["status"] == "executing":
                a["status"] = "unconfirmed"
        await routing.record(current, "failed", "error", message, error=message)


async def _step(row: st.Row) -> None:
    if row.get("role"):
        await role_worker.step(row)
    elif row["state"] == "queued":
        await (_prefetch(row) if row.get("economy") and not row.get("prefetched") else _send(row))
    elif row["state"] == "running":
        await _poll(row)
    elif row["state"] == "sending":
        await sending.recover(row, decision.permissions)
    elif datetime.now(UTC) - datetime.fromisoformat(row["at"]) > timedelta(minutes=3):
        await _fail(row["id"], "После прерывания нет подтверждения операции. Проверьте журнал и источник")


def _order(row: st.Row) -> tuple[int, str]:
    """Events of a role go by urgency, then by age. Other agents work by age alone."""
    return (row["rank"] if row.get("role") else 0, row["created"])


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
    await role_worker.intake()
    rows = sorted(await store.rows(states=ACTIVE), key=_order)
    # Finish one exchange before the next event of the same conversation reads its memory.
    ready = {}
    for row in rows:
        ready.setdefault((not row.get("role") and decision.memory_key(row)) or row["id"], row)
    agents: dict[str, list[st.Row]] = {}
    for row in ready.values():
        if (row.get("due") or "") > st.clock():
            continue
        agents.setdefault(row["agent"], []).append(row)
    await asyncio.gather(*(_advance(batch) for batch in agents.values()))


async def _advance(batch: list[st.Row]) -> None:
    for row in batch:
        try:
            await _step(row)
        except sending.Superseded:
            continue
        except Exception as exc:
            # A transient poll failure cannot have caused a side effect. The next tick can poll again.
            current = await store.require(row["id"])
            if current["state"] == "running" and isinstance(exc, HTTPException) and exc.status_code >= 500:
                continue
            await _fail(row["id"], str(exc.detail) if isinstance(exc, HTTPException)
                        else "Ошибка обработки. Проверьте журнал и состояние операции")
