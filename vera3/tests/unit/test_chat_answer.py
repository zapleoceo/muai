"""Private Telegram questions, from the incoming event through the durable owner outbox."""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from bot_telegram import bot, brain
from bot_telegram import chat_answer as chat
from bot_telegram import office_closures as view
from bot_telegram.owner_mail_worker import deliver_due
from sqlalchemy import select
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.office import chat_answer as answers
from vera_shared.projects.rules import OWNER_TG_ID as OWNER
from vera_shared.room import office_closures
from vera_shared.timeutil import utc_naive_now

META = {"private": True, "role": "user", "chat_id": OWNER, "sender_id": OWNER, "msg_id": 71, "forwarded": False,
            "verify_reply_id": 72}
TASK = "vera-inbox-1"
QUERY = "Сколько писем было за неделю"


def test_scope():
    assert answers.question(QUERY)
    assert not answers.question("Сколько групп IT STEP?")
    assert not answers.question("Открой карточку")
    assert answers.target("vera_chat", META) == 72
    for change in ({"forwarded": True}, {"chat_id": 4}, {"private": False}, {"role": "vera"},
                   {"verify_reply_id": 60}, {"sender_id": 5}):
        assert answers.target("vera_chat", {**META, **change}) is None
    assert answers.target("telegram", META) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["first", "later", "timeout", "final_first"])
async def test_single_message(sqlite_db, monkeypatch, order):
    await configure()
    item = event(1, source="vera_chat", meta=META, received_at=utc_naive_now(), project="veranda")
    item.content_text, item.source_event_id = QUERY, f"tg:{OWNER}:71:user"
    await add(sqlite_db, item)
    edit = AsyncMock()
    if order == "first":
        await answers.preview(1, 72, "Два письма", edit)
    agent = AsyncMock()
    await rapid.process_event(await lease(1), agent=agent)
    agent.assert_not_awaited()
    if order == "later":
        await answers.preview(1, 72, "Два письма", edit)
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", TASK))
        assert task.personal and task.responsible == "DOT" and "Сравни" in task.next_action
        notes = list(await db.scalars(select(RoomTaskEventRow.text).where(RoomTaskEventRow.task_id == TASK)))
        assert sum("Два письма" in (note or "") for note in notes) == int(order in ("first", "later"))
    answer = answers.CONFIRM if order == "first" else "Три письма"
    card = office_closures.Card(TASK, answer, authored=True)
    monkeypatch.setattr(office_closures, "digest_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(office_closures, "_closed", AsyncMock(return_value=[(100, card, task)]))
    monkeypatch.setattr(office_closures, "_queued", AsyncMock())
    now = utc_naive_now()
    await office_closures.sort_closures(datetime.now(UTC), now, view.done_html)
    if order == "final_first":
        await answers.preview(1, 72, "Устаревший ответ", edit)
        edit.assert_not_awaited()
    telegram = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
    monkeypatch.setattr(bot, "bot", telegram)
    monkeypatch.setattr(bot, "OWNER_ID", OWNER)
    monkeypatch.setattr(chat, "save_event", AsyncMock())
    assert await deliver_due(bot.send_to_owner, now) == 1
    assert await deliver_due(bot.send_to_owner, now) == 0
    telegram.send_message.assert_not_awaited()
    telegram.edit_message_text.assert_awaited_once()
    call = telegram.edit_message_text.await_args
    assert call.kwargs["message_id"] == 72 and call.kwargs["chat_id"] == OWNER
    assert call.args[0] == ("✅ Два письма" if order == "first" else "✅ Три письма")
    assert chat.save_event.await_args.kwargs["reply_to_msg_id"] == 71


@pytest.mark.asyncio
async def test_timeout_leaves_pending_without_technical_reply(monkeypatch):
    reply = SimpleNamespace(message_id=72, edit_text=AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(id=OWNER), reply=AsyncMock(return_value=reply),
                              message_id=71, date=None, reply_to_message=None)
    monkeypatch.setattr(chat, "save_event", AsyncMock(return_value=1))
    monkeypatch.setattr(chat, "ask_brain", AsyncMock(side_effect=TimeoutError))
    await chat.begin(message, QUERY)
    message.reply.assert_awaited_once_with(chat.WAITING)
    assert chat.save_event.await_args.kwargs["verify_reply_id"] == 72
    assert chat.ask_brain.await_args.kwargs["preview"]
    reply.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_an_edit_is_not_a_new_send(monkeypatch):
    monkeypatch.setattr(chat, "save_event", AsyncMock())
    telegram = SimpleNamespace(edit_message_text=AsyncMock(
        side_effect=TelegramBadRequest(method=None, message="Bad Request: message is not modified")))
    assert await chat.verified(telegram, OWNER, 72, 71, "✅ Да", "✅ Да") == 72


@pytest.mark.asyncio
async def test_preview_uses_memory_without_agent_loop(monkeypatch):
    post = AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"answer": "Да", "provider": "test"}))
    monkeypatch.setattr(brain.httpx.AsyncClient, "post", post)
    await brain.ask_brain(QUERY, OWNER, OWNER, preview=True)
    payload = post.await_args.kwargs["json"]
    assert payload["budget"] == "live" and not payload["use_agent"] and not payload.get("quick")


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [True, False])
async def test_private_telegram_incoming(monkeypatch, repeat):
    reply = SimpleNamespace(message_id=72, edit_text=AsyncMock(), delete=AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(id=OWNER, type="private"), from_user=SimpleNamespace(id=OWNER),
                              text=QUERY, reply=AsyncMock(return_value=reply), message_id=71, date=None,
                              reply_to_message=None, forward_origin=None)
    monkeypatch.setattr(bot, "OWNER_ID", OWNER)
    post = AsyncMock(return_value=SimpleNamespace(status_code=201, json=lambda: {"deduped": repeat, "event_id": 1}))
    monkeypatch.setattr(brain.httpx.AsyncClient, "post", post)
    monkeypatch.setattr(chat, "ask_brain", AsyncMock(return_value=brain.BrainAnswer("Три < 4", "test", 0, 1, 2)))

    async def show(event_id, mid, text, edit):
        assert (event_id, mid) == (1, 72)
        await edit(text)

    monkeypatch.setattr(answers, "preview", show)
    await bot.on_message(message)
    assert post.await_args.kwargs["json"]["metadata"]["verify_reply_id"] == 72
    if repeat:
        reply.delete.assert_awaited_once()
        chat.ask_brain.assert_not_awaited()
    else:
        assert reply.edit_text.await_args.args[0] == "⚡ Три &lt; 4"


def test_no_checkmark_without_result_and_safe_long_answer():
    assert not view.done_html(office_closures.Card(TASK, "", verification=True)).startswith("✅")
    long = view.done_html(office_closures.Card(TASK, "слово " * 1000, verification=True))
    assert long.startswith("✅") and "Открыть в Пульте" in long and len(long) < 4096
