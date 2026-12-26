"""A transaction cancelled by Postgres (deadlock 40P01, serialization 40001) runs again whole; any other error does not."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from console_kit import client, console_app
from dashboard.console.inbox import clarifications
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from vera_shared.db import tx_retry
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.tx_retry import ATTEMPTS, TransactionCancelled, run_transaction
from vera_shared.inbox.clarification import KIND, request_clarification
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SECRET = "Секретный текст ответа владельца"


def _cancelled(code: str = "40P01") -> DBAPIError:
    orig = Exception("driver")
    orig.sqlstate = code
    return DBAPIError("UPDATE", {}, orig)


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    pauses = []

    async def pause():
        pauses.append(1)

    monkeypatch.setattr(tx_retry, "_pause", pause)
    return pauses


async def _rows() -> int:
    async with get_session() as db:
        return await db.scalar(select(func.count()).select_from(Item).where(Item.kind == "probe"))


def _work(failures: list[Exception]):
    """A transaction that writes a row and then fails with the next error of the list, if there is one."""
    calls: list[object] = []

    async def work(db):
        calls.append(db)
        db.add(Item(kind="probe", id=f"try-{len(calls)}", body={"n": len(calls)}))
        await db.flush()
        if failures:
            raise failures.pop(0)
        return "written"

    return work, calls


@pytest.mark.parametrize("code", ["40P01", "40001"])
async def test_a_cancelled_transaction_runs_again_in_a_new_session(sqlite_db, code, _no_pause):
    work, calls = _work([_cancelled(code)])
    assert await run_transaction(work) == "written"
    assert len(calls) == 2 and calls[0] is not calls[1]
    assert await _rows() == 1  # the first try was rolled back whole, the second one stands
    assert len(_no_pause) == 1


@pytest.mark.parametrize("error", [_cancelled("23505"), _cancelled("55P03"), _cancelled("57014"), ValueError("no"),
                                   RuntimeError("no")], ids=lambda e: type(e).__name__)
async def test_any_other_error_is_not_repeated(sqlite_db, error, _no_pause):
    work, calls = _work([error])
    with pytest.raises(type(error)) as raised:
        await run_transaction(work)
    assert raised.value is error and len(calls) == 1 and not _no_pause
    assert await _rows() == 0


async def test_three_cancelled_tries_end_in_a_refusal(sqlite_db, _no_pause):
    assert ATTEMPTS == 3
    work, calls = _work([_cancelled() for _ in range(ATTEMPTS + 2)])
    with pytest.raises(TransactionCancelled):
        await run_transaction(work)
    assert len(calls) == 3 and len(_no_pause) == 2 and await _rows() == 0


async def test_the_second_cancellation_is_still_repeated(sqlite_db):
    work, calls = _work([_cancelled(), _cancelled("40001")])
    assert await run_transaction(work) == "written" and len(calls) == 3 and await _rows() == 1


async def test_the_log_has_no_text(sqlite_db, caplog):
    async def work(db):
        orig = Exception(SECRET)  # the driver error and its statement parameters carry the text
        orig.sqlstate = "40P01"
        raise DBAPIError("UPDATE x SET body=:body", {"body": SECRET}, orig)

    with caplog.at_level(logging.DEBUG), pytest.raises(TransactionCancelled):
        await run_transaction(work)
    assert caplog.records and SECRET not in caplog.text


# ---- the two entrances of the owner's answer


async def _question() -> int:
    now = utc_naive_now()
    async with get_session() as db:
        event = EventRow(source="gmail", source_event_id="retry", metadata_={}, received_at=now, occurred_at=now)
        db.add(event)
        await db.flush()
        ident = event.id
        assert await request_clarification(db, ident, "Для какого проекта?")
    return ident


async def _answer_of(ident) -> dict:
    async with get_session() as db:
        return (await db.get(Item, (KIND, str(ident)))).body


def _cancel_first(monkeypatch, module, name, times):
    """The real function, but its first `times` calls fail after writing, as a deadlock does."""
    real, calls = getattr(module, name), []

    async def wrapper(db, *args, **kwargs):
        calls.append(1)
        result = await real(db, *args, **kwargs)
        if len(calls) <= times:
            raise _cancelled()
        return result

    monkeypatch.setattr(module, name, wrapper)
    return calls


async def test_the_panel_answer_survives_a_deadlock(sqlite_db, monkeypatch):
    ident = await _question()
    calls = _cancel_first(monkeypatch, clarifications, "answer_clarification", 2)
    async with client(console_app()) as api:
        reply = await api.post(f"/console/api/inbox/{ident}/clarification", json={"answer": SECRET})
    assert reply.status_code == 200 and reply.json() == {"accepted": True} and len(calls) == 3
    body = await _answer_of(ident)
    assert body["status"] == "answered" and body["answer"] == SECRET and not body.get("history")


async def test_the_panel_refuses_after_three_deadlocks_and_stores_nothing(sqlite_db, monkeypatch):
    ident = await _question()
    calls = _cancel_first(monkeypatch, clarifications, "answer_clarification", 99)
    async with client(console_app()) as api:
        reply = await api.post(f"/console/api/inbox/{ident}/clarification", json={"answer": SECRET})
    assert reply.status_code == 503 and reply.json()["detail"] == clarifications.REFUSED_BUSY and len(calls) == 3
    assert SECRET not in reply.text
    assert "Текст остался в поле" in reply.json()["detail"]
    assert (await _answer_of(ident))["status"] == "open"


async def test_the_panel_does_not_repeat_a_refusal_of_the_rule(sqlite_db, monkeypatch):
    ident = await _question()
    monkeypatch.setattr(clarifications, "answer_clarification", AsyncMock(side_effect=ValueError("нельзя")))
    async with client(console_app()) as api:
        reply = await api.post(f"/console/api/inbox/{ident}/clarification", json={"answer": SECRET})
    assert reply.status_code == 422 and clarifications.answer_clarification.await_count == 1


async def test_the_bot_answer_survives_a_deadlock(sqlite_db, monkeypatch):
    calls = []

    async def record_reply(db, link, key, incoming, text):
        calls.append(db)
        db.add(Item(kind="probe", id=f"bot-{len(calls)}", body={}))
        await db.flush()
        if len(calls) == 1:
            raise _cancelled()
        return "ok"

    monkeypatch.setattr(office, "record_reply", record_reply)
    assert await office._answer("1:2:3", 5, SECRET) == "ok"
    assert len(calls) == 2 and calls[0] is not calls[1] and await _rows() == 1


async def test_the_bot_gives_up_after_three_deadlocks(sqlite_db, monkeypatch):
    record_reply = AsyncMock(side_effect=[_cancelled(), _cancelled(), _cancelled(), "late"])
    monkeypatch.setattr(office, "record_reply", record_reply)
    with pytest.raises(TransactionCancelled):
        await office._answer("1:2:3", 5, SECRET)
    assert record_reply.await_count == 3
