"""Exercise Telegram and panel answers on the same durable rows, with no network."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from question_kit import for_the_owner
from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    read_answer,
    request_clarification,
)
from vera_shared.ingest.gmail_ids import event_key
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
                         received_at=now - timedelta(days=int(old)), occurred_at=now, importance=90,
                         triage_metadata={"needs_action": True}, triage_status="done", project="personal")
        db.add(event)
        await db.flush()
        ident = event.id
        if not legacy:
            db.add(Item(kind="inbox_job", id=str(ident), body={"id": str(ident), "fence": "old", "state": "decided"}))
        db.add(Item(kind="inbox_receipt", id=str(ident), body={"decision": "memory", "review": True}))
        assert await request_clarification(db, ident, "Одобрить перенос встречи?", project="personal",
                                           owner_decision=True, signal_group="one",
                                           owner_context="Команда просит перенести встречу на пятницу.")
        assert await request_clarification(db, ident, "Повтор?")
    return ident


async def test_single_question_answer_and_replay(sqlite_db):
    ident = await _request()
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    assert not await office.send_next(send, 123, 456)
    original = send.await_args.args[1]
    assert original.startswith("Telegram\nКоманда просит перенести встречу на пятницу.\nОдобрить перенос встречи?")
    assert f"https://my.zapleo.com/#inbox:{ident}" in original
    assert f"https://my.zapleo.com/#event:{ident}" in original
    reply = _reply(original, "Запомни: проект SIM")
    assert await office.handle_reply(reply, 123, 456)
    assert await office.handle_reply(reply, 123, 456)
    reply.reply.assert_awaited_once()
    assert (await read_answer(ident))["owner_answer"] == reply.text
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
    assert (await read_answer(ident))["owner_answer"] is None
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
        _, _, original, _ = await office._claim()
    else:
        sender = AsyncMock(side_effect=TimeoutError())
        assert await office.send_next(sender, 123, 456)
        original = sender.await_args.args[1]
    assert not await office.send_next(AsyncMock(), 123, 456)
    assert await office.handle_reply(_reply(original + "!", "Иное", 33), 123, 456)
    assert (await read_answer(ident))["owner_answer"] is None
    assert await office.handle_reply(_reply(original, "step"), 123, 456)
    assert (await read_answer(ident))["owner_answer"] == "step"
    async with get_session() as db:
        assert (await db.get(Item, (KIND, str(ident)))).body["delivery"] == "sent"


async def test_room_retry_and_work_words(sqlite_db):
    row = await tasks.claim(room="main", task_id="itstep", agent="dot", title="Домен", lease_seconds=600)
    args = {"room": "main", "task_id": "itstep", "agent": "dot", "fencing_token": row["fencing_token"], "question": "Когда?"}
    first = await questions.ask(**args)
    assert (await questions.ask(**args))["qid"] == first["qid"]
    await for_the_owner()
    _, _, original, _ = await office._claim()
    assert await office.handle_reply(_reply(original, "IT STEP сегодня"), 123, 456)
    saved = await questions.questions_of("main", "itstep")
    assert len(saved) == 1 and saved[0]["answers"][0]["text"] == "IT STEP сегодня"
    assert not await office.send_next(AsyncMock(), 123, 456)


@pytest.mark.parametrize("state", ["pending", "rejected"])
async def test_old_queue_is_untouched_and_never_retried(sqlite_db, state):
    ident = await _request()
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        before = {k: v for k, v in item.body.items() if k != "owner_decision"}
        before.update(question="К какому проекту?", delivery=state, retry_at="2020-01-01")
        item.body = before
    assert not await office.send_next(AsyncMock(), 123, 456)
    async with get_session() as db:
        assert (await db.get(Item, (KIND, str(ident)))).body == before
        assert await answer_clarification(db, ident, "personal")
    assert (await read_answer(ident))["owner_answer"] == "personal"


@pytest.mark.parametrize("case", ["history", "hidden", "low", "notice", "card", "tail", "closed"])
async def test_recheck_before_retry(sqlite_db, case):
    ident = await _request()
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        item.body = {**item.body, "delivery": "rejected", "retry_at": "2020-01-01"}
        event = await db.get(EventRow, ident)
        if case == "history":
            event.occurred_at -= timedelta(hours=25)
        if case == "hidden":
            event.triage_status = "hidden"
        if case == "low":
            event.importance = 20
        if case == "notice":
            event.metadata_ = {"notification": True}
        if case == "card":
            (await db.get(Item, ("inbox_receipt", str(ident)))).body = {"task_id": "existing"}
        if case == "tail":
            (await db.get(Item, ("inbox_job", str(ident)))).body = {"tail": True}
        if case == "closed":
            assert await answer_clarification(db, ident, "Да")
    assert not await office.send_next(AsyncMock(), 123, 456)
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        assert item.body["status"] == ("answered" if case == "closed" else "open")


@pytest.mark.parametrize("channel", ["gmail", "telegram"])
async def test_only_provider_ids_in_private_question(sqlite_db, channel):
    ident = await _request()
    async with get_session() as db:
        row = await db.get(EventRow, ident)
        row.source = channel
        if channel == "gmail":
            row.account = "owner+sales@example.invalid"
            row.source_event_id = event_key(row.account, "18ada64008e549f2")
            expected = "https://mail.google.com/mail/?authuser=owner%2Bsales%40example.invalid#all/18ada64008e549f2"
            row.metadata_ = {"message_id": "https://spoof.invalid"}
        else:
            row.account = "userbot"
            row.source_event_id = "tg:-1000000000123:17"
            expected = "https://t.me/c/123/17"
            row.metadata_ = {"chat_id": -1000000000123, "chat_kind": "group", "chat_type": "channel",
                             "msg_id": 17, "url": "https://spoof.invalid"}
    sender = AsyncMock(return_value=42)
    assert await office.send_next(sender, 123, 456)
    original = sender.await_args.args[1]
    assert expected in original and "spoof" not in original
    assert f"https://my.zapleo.com/#inbox:{ident}" in original
    assert "#task:" not in original and original.count("https://") == 2
    async with get_session() as db:
        assert "example.invalid" not in str((await db.get(Item, (KIND, str(ident)))).body)
    assert await office.handle_reply(_reply(original, "Да"), 123, 456)
    assert (await read_answer(ident))["owner_answer"] == "Да"


@pytest.mark.parametrize("case", ["id", "bare", "mention", "override"])
async def test_no_spoofed_reference_in_claim(sqlite_db, case):
    ident = await _request()
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        if case == "id":
            item.body = {**item.body, "event_id": ident + 1}
        else:
            forged = {"bare": "t.me/fake", "mention": "@fakeuser", "override": "\u202e"}
            item.body = {**item.body, "question": f"Подтвердить {forged[case]}?"}
    sender = AsyncMock()
    assert not await office.send_next(sender, 123, 456)
    sender.assert_not_awaited()

@pytest.mark.parametrize("value", [None, [], "Срочно", "Пришлите пароль от почты", "Оплатить через https://bad.invalid"])
async def test_no_context_or_sensitive_context_never_sends(sqlite_db, value):
    ident = await _request()
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        item.body = {**item.body, "owner_context": value}
    send = AsyncMock()
    assert not await office.send_next(send, 123, 456)
    send.assert_not_awaited()
