"""Exercise Telegram and panel answers on the same durable rows, with no network."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    owner_answer,
    request_clarification,
)
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def _reply(original: str, text: str, mid: int = 42):
    chat = SimpleNamespace(type="private", id=123)
    sent = SimpleNamespace(message_id=mid, text=original, chat=chat, from_user=SimpleNamespace(id=456))
    return SimpleNamespace(message_id=mid+1, text=text, chat=chat, from_user=SimpleNamespace(id=123),
                           reply_to_message=sent, reply=AsyncMock())


async def _request(*, old=False, legacy=False):
    now = utc_naive_now()
    async with get_session() as db:
        db.add(Item(kind="inbox", id="recovery", body={"since": (now-timedelta(hours=1)).isoformat()}))
        event = EventRow(source="telegram", source_event_id="msg", metadata_={"chat_id": "15"},
                         received_at=now - timedelta(days=int(old)), occurred_at=now)
        db.add(event)
        await db.flush()
        ident = event.id
        if not legacy:
            db.add(Item(kind="inbox_job", id=str(ident), body={"id": str(ident), "fence": "old", "state": "decided"}))
        db.add(Item(kind="inbox_receipt", id=str(ident), body={"decision": "memory", "review": True}))
        assert await request_clarification(db, ident, "Какой проект?")
        assert await request_clarification(db, ident, "Повтор?")
    return ident


async def test_single_question_answer_and_replay(sqlite_db):
    ident = await _request()
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    assert not await office.send_next(send, 123, 456)
    original = send.await_args.args[1]
    assert "Какой проект?" in original
    assert f"https://my.zapleo.com/#inbox:{ident}" in original
    reply = _reply(original, "Запомни: проект SIM")
    assert await office.handle_reply(reply, 123, 456)
    assert await office.handle_reply(reply, 123, 456)
    reply.reply.assert_awaited_once()
    assert await owner_answer(ident) == reply.text
    async with get_session() as db:
        job = await db.get(Item, ("inbox_job", str(ident)))
        assert job.body["state"] == "queued" and "due" in job.body
        assert job.body["clarification"] and "fence" not in job.body
        assert (await db.get(Item, ("inbox_receipt", str(ident)))).body["decision"] == "pending"
        assert await db.scalar(select(func.count()).select_from(Item).where(Item.kind == "inbox_project_source")) == 1
        job.body = {"state": "decided"}
    async with get_session() as db:
        assert not await answer_clarification(db, ident, "Иное")
        assert not await request_clarification(db, ident, "Ещё вопрос?")
        assert (await db.get(Item, ("inbox_job", str(ident)))).body == {"state": "decided"}


async def test_legacy_panel_answer_rollback_and_no_blast(sqlite_db):
    ident = await _request(old=True, legacy=True)
    assert not await office.send_next(AsyncMock(), 123, 456)
    with pytest.raises(RuntimeError):
        async with get_session() as db:
            assert await answer_clarification(db, ident, "Вера")
            raise RuntimeError("rollback")
    assert await owner_answer(ident) is None
    async with get_session() as db:
        assert (await db.get(Item, (KIND, str(ident)))).body["delivery"] == "manual"
        assert not await db.get(Item, ("inbox_job", str(ident)))
        assert await answer_clarification(db, ident, "Только сейчас: Вера")
        assert (await db.get(Item, ("inbox_job", str(ident)))).body["clarification"]
        assert not await db.scalar(select(Item).where(Item.kind == "inbox_project_source"))


@pytest.mark.parametrize("crash", [False, True])
async def test_recover_uncommitted_receipt_without_resending(sqlite_db, crash):
    ident = await _request()
    if crash:
        _, _, original = await office._claim()
    else:
        sender = AsyncMock(side_effect=TimeoutError())
        assert await office.send_next(sender, 123, 456)
        original = sender.await_args.args[1]
    assert not await office.send_next(AsyncMock(), 123, 456)
    assert await office.handle_reply(_reply(original + "!", "Иное", 33), 123, 456)
    assert await owner_answer(ident) is None
    assert await office.handle_reply(_reply(original, "step"), 123, 456)
    assert await owner_answer(ident) == "step"
    async with get_session() as db:
        assert (await db.get(Item, (KIND, str(ident)))).body["delivery"] == "sent"


async def test_room_retry_and_work_words(sqlite_db):
    row = await tasks.claim(room="main", task_id="itstep", agent="dot", title="Домен", lease_seconds=600)
    args = {"room": "main", "task_id": "itstep", "agent": "dot", "fencing_token": row["fencing_token"], "question": "Когда?"}
    first = await questions.ask(**args)
    assert (await questions.ask(**args))["qid"] == first["qid"]
    _, _, original = await office._claim()
    assert await office.handle_reply(_reply(original, "IT STEP сегодня"), 123, 456)
    saved = await questions.questions_of("main", "itstep")
    assert len(saved) == 1 and saved[0]["answers"][0]["text"] == "IT STEP сегодня"
    assert not await office.send_next(AsyncMock(), 123, 456)
