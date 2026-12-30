"""One model turn: the exact request is saved before the POST and the same Broker job is found after a restart.

A turn that may have reached the Broker is never replaced by a new one. The same request goes out again under
the same Idempotency-Key while the Broker certainly remembers it; otherwise the event ends as failed with the
reason, for a person to check.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from vera_shared.llm.subscription_route import UNAVAILABLE
from vera_shared.llm.usage_receipts import usage_fields, usage_meter, whole_input

from dashboard.console import studio_broker
from dashboard.console.department import routing, store
from dashboard.console.studio_team import engine
from dashboard.console.studio_team import state as st

Row = dict[str, Any]
Hold = Callable[[Row, Row], Awaitable[None]]
KEY_LIFE = timedelta(days=6)  # the Broker deletes a finished job with its key after 7 days
SILENCE = timedelta(minutes=3)  # a sender without a sign of life for this long is gone
PAUSE = 60
REPAIRS = 2  # per event: repeats after a result that cannot be used
UNCONFIRMED = "unconfirmed"
UNANSWERED = "Брокер не подтвердил запрос. Тот же запрос будет отправлен ещё раз"
TEMPORARY = (401, 403, 408, 429)  # says nothing about an earlier POST with this key
_SUMS = ("tokens_in", "tokens_out", "cache_read_tokens", "cost_usd", "billed_usd")


class Superseded(Exception):
    """The event has moved on while this sender was busy. Nothing left the server."""


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


async def postpone(row: Row, message: str, seconds: int, **updates: object) -> None:
    """The same step again later. A repeated reason does not grow the journal."""
    async with st.atomic():
        if not (row := await store.current(row)):
            return
        updates = {**updates, "due": after(seconds)}
        if row["trace"][-1]["message"] == message:
            await store.save({**row, **updates})
        else:
            await routing.record(row, row["state"], "agent", message, **updates)


async def reserve(row: Row, **updates: object) -> tuple[Row, Row]:
    """Take the next turn. Its ticket is the Broker idempotency key."""
    async with st.atomic():
        if not await store.current(row):
            raise Superseded
        last = await store.last_call(row["id"])
        n = last["n"] + 1 if last else 0
        row = await routing.record(row, "sending", "agent", "Передача запроса Брокеру", due=None, **updates)
        call = await store.save_call({
            "run_id": row["id"], "n": n, "ticket": str(uuid5(NAMESPACE_URL, f"department:{row['id']}:{n}")),
            "state": "reserved", "created_at": _now()})
    return row, call


async def _live(call: Row, state: str) -> tuple[Row, Row]:
    row, last = await store.require(call["run_id"]), await store.last_call(call["run_id"])
    if row["state"] != "sending" or not last or (last["n"], last["state"]) != (call["n"], state):
        raise Superseded
    return row, last


def hold(call: Row) -> Hold:
    """The step right before the POST: save the request exactly as it will be sent."""
    async def save(request: Row, target: Row) -> None:
        async with st.atomic():
            _, last = await _live(call, "reserved")
            await store.save_call({**last, "state": "sent", "request": request, "target": target, "sent_at": _now()})
    return save


async def _accepted(call: Row, job: int) -> None:
    try:
        async with st.atomic():
            row, last = await _live(call, "sent")
            await store.save_call({**last, "state": "accepted", "job_id": job})
            await engine.accept(call["ticket"], job)
            await routing.record(row, "running", "agent", f"Запрос №{job}", jobs=[*row["jobs"], job],
                                 started_at=row.get("started_at") or st.clock(), due=None, error=None)
    except Superseded:
        if (await store.require(call["run_id"]))["state"] == "cancelled":
            await engine.cancel_quietly(job)


async def lost(row: Row, reason: str) -> None:
    """The Broker accepted the turn but its result cannot be checked. It may have run, so there is no new one."""
    async with st.atomic():
        if row := await store.current(row):
            call = await store.last_call(row["id"])
            await store.save_call({**call, "state": UNCONFIRMED})
            await routing.record(row, "failed", "error", reason, error=reason, due=None)


async def give_up(call: Row, reason: str) -> None:
    """The job cannot be confirmed: a final visible state, no new POST."""
    async with st.atomic():
        row, last = await _live(call, "sent")
        await store.save_call({**last, "state": UNCONFIRMED})
        await routing.record(row, "failed", "error", reason, error=reason, due=None)


async def _uncertain(call: Row, exc: Exception, *, first: bool) -> None:
    """Decide what a failed POST says about the job. A definite refusal of the first POST is raised."""
    row, _ = await _live(call, "sent")
    status = exc.status if isinstance(exc, studio_broker.BrokerError) else None
    if status == 409 and getattr(exc, "kind", None) == UNAVAILABLE and not first:
        await postpone(row, UNANSWERED, PAUSE)  # the first POST may still have made a job
    elif status == 409 and getattr(exc, "kind", None) != UNAVAILABLE:
        await _adopt(row, call, exc.existing_job_id)
    elif status is None or status >= 500 or (status in TEMPORARY and not first):
        await postpone(row, UNANSWERED, PAUSE)
    elif first:
        async with st.atomic():
            _, last = await _live(call, "sent")
            await store.save_call({**last, "state": "refused"})
        raise exc
    else:
        await give_up(call, f"Брокер отклонил повтор запроса ({status}). Сверьте запуск вручную")


async def _adopt(row: Row, call: Row, job: int | None) -> None:
    """The key is taken. Join that job only when it carries the ticket of this turn."""
    if job is None:
        await give_up(call, "Брокер знает этот запрос, но не назвал запуск. Сверьте его вручную")
        return
    try:
        ours = (await studio_broker.job(job)).get("trace_id") == call["ticket"]
    except studio_broker.BrokerError as exc:
        if exc.status != 404:
            await postpone(row, UNANSWERED, PAUSE)
            return
        ours = False
    if ours:
        await _accepted(call, job)
    else:
        await give_up(call, f"Ключ запроса занят запуском №{job}, он не подтверждён как наш. Сверьте вручную")


async def deliver(call: Row, post: Callable[[], Awaitable[Row]]) -> None:
    """The first POST of a turn."""
    try:
        job = await post()
        await _accepted(call, job["job_id"])
    except Superseded:
        raise
    except Exception as exc:
        last = await store.last_call(call["run_id"])
        if not last or (last["n"], last["state"]) != (call["n"], "sent"):
            raise  # nothing has been sent
        await _uncertain(call, exc, first=True)


async def recover_request(call: Row) -> Row:
    """Replay the saved request within the Broker's existing key retention window."""
    sent_at = call["sent_at"]
    if isinstance(sent_at, str):
        sent_at = datetime.fromisoformat(sent_at).replace(tzinfo=None)
    if _now() - sent_at > KEY_LIFE:
        raise HTTPException(409, "Брокер мог уже удалить этот запуск. Новый не создан, сверьте вручную")
    return await studio_broker.post_job(call["request"], call["ticket"], call["target"])


async def recover(row: Row, permit: Callable[[Row], Awaitable[object]]) -> None:
    """Continue an interrupted send without a second run of the model."""
    if not row.get("due") and datetime.now(UTC) - datetime.fromisoformat(row["at"]) <= SILENCE:
        return
    call = await store.last_call(row["id"])
    if call and call["state"] == "reserved":
        async with st.atomic():
            row, call = await _live(call, "reserved")
            await store.save_call({**call, "state": "dropped"})
            await engine.drop(call["ticket"], "Отправка прервана до обращения к Брокеру")
            await routing.record(row, "queued", "agent", "Отправка прервана до обращения к Брокеру", due=None)
        return
    if not call or call["state"] != "sent":
        raise HTTPException(409, "После прерывания нет подтверждения операции. Проверьте журнал и источник")
    if _now() - call["sent_at"] > KEY_LIFE:
        await give_up(call, "Брокер мог уже удалить этот запуск. Новый не создан, сверьте вручную")
        return
    await permit(row)
    try:
        job = await recover_request(call)
        await _accepted(call, job["job_id"])
    except Superseded:
        raise
    except Exception as exc:
        await _uncertain(call, exc, first=False)


async def close(row: Row, state: str, job: Row, *, reply: Row | None = None) -> Row | None:
    """The turn is over: its spend goes to the turn and to the total of the event, once."""
    async with st.atomic():
        if not (row := await store.current(row)):
            return None
        call = await store.last_call(row["id"])
        if call["state"] != "accepted":
            return row
        usage, short = usage_fields(job), False
        if usage["tokens_in"] is not None:
            usage["tokens_in"], short = whole_input(usage["tokens_in"], job.get("provider"), usage_meter(job))
        await store.save_call({**call, **usage, "state": state, "reply": reply})
        if state == "done":
            row |= {key: empty for key, empty in (("broken", 0), ("waits", None)) if row.get(key)}
        total = row.get("spend") or {"turns": 0}
        total = {**total, "turns": total["turns"] + 1,
                 **{k: total.get(k, 0) + usage[k] for k in _SUMS if usage[k] is not None},
                 **({"input_min": 1} if short else {})}
        return await store.save({**row, "spend": total})
