"""Real Room transactions and synthetic Telegram messages. No Telegram network calls."""
from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bot_telegram import bot
from bot_telegram import office_questions as office
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import messages, questions, tasks

pytestmark = pytest.mark.asyncio
OWNER = 7321000001
BOT = bot.bot.id


def reply(mid=101, text="Первый ответ", *, owner=OWNER, sender=BOT, chat=OWNER, kind="private", update=501):
    chat = NS(id=chat, type=kind)
    original = NS(chat=chat, message_id=mid, from_user=NS(id=sender), text="Вопрос Офиса №1")
    return NS(chat=chat, from_user=NS(id=owner), reply_to_message=original, message_id=update,
              text=text, reply=AsyncMock())


async def ask(task_id="order", agent="dot", room="main", text="Какой <домен> & канал?"):
    row = await tasks.claim(room=room, task_id=task_id, agent=agent, title="Запуск", lease_seconds=600)
    key = {"room": room, "task_id": task_id, "agent": agent, "fencing_token": row["fencing_token"]}
    question = await questions.ask(**key, question=text)
    return {**key, "qid": question["qid"]}


async def test_multiple_questions_out_of_order_and_ack(sqlite_db):
    first = await ask()
    second = (await questions.ask(room="main", task_id="order", agent="dot",
                                  fencing_token=first["fencing_token"], question="Когда?"))["qid"]
    other = await ask("billing", agent="claude")
    sender = AsyncMock(side_effect=[101, 102, 103])
    for _ in range(3):
        assert await office.send_next(sender, OWNER, BOT)
    assert not await office.send_next(sender, OWNER, BOT)
    html, plain = sender.await_args_list[0].args
    assert "&lt;домен&gt; &amp;" in html and "order" in plain and "dot" in plain
    assert str(first["qid"]) in plain
    for mid, text in [(103, "Биллинг"), (102, "В пятницу"), (101, "Мой домен")]:
        msg = reply(mid, text, update=mid + 500)
        assert await office.handle_reply(msg, OWNER, BOT)
        assert await office.handle_reply(msg, OWNER, BOT)
        msg.reply.assert_awaited_once()
    records = await questions.questions_of("main", "order")
    assert [q["answers"][0]["text"] for q in records] == ["Мой домен", "В пятницу"]
    assert all(len(q["answers"]) == 1 and q["answers"][0]["by"] == "owner" for q in records)
    history = [m for m in await messages.history(room="main", limit=20) if m["from"] == "owner"]
    assert len(history) == 3
    assert {(m["task_id"], m["to"], m["in_reply_to"]) for m in history} == {
        ("order", "dot", questions.question_message_id(first["qid"])),
        ("order", "dot", questions.question_message_id(second)),
        ("billing", "claude", questions.question_message_id(other["qid"])),
    }
    await questions.ack(**first)
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "order"))).status == "blocked"
    await questions.ack(**{**first, "qid": second})
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "order"))).status == "in_progress"


async def test_only_direct_reply_in_owner_chat_bypasses_brain(sqlite_db, monkeypatch):
    await ask()
    monkeypatch.setattr(bot, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot, "save_event", AsyncMock())
    monkeypatch.setattr(bot, "ask_brain", AsyncMock())
    send = AsyncMock(return_value=NS(message_id=101))
    monkeypatch.setattr(bot.bot, "send_message", send)
    await office.send_next(lambda h, p: bot.send_to_owner(h, p, question=True), OWNER, BOT)
    assert send.await_args.args[0] == OWNER
    assert send.await_args.kwargs["reply_markup"].force_reply
    for msg in (reply(owner=1), reply(sender=44), reply(chat=2), reply(kind="group")):
        assert not await office.handle_reply(msg, OWNER, BOT)
        msg.reply.assert_not_awaited()
    unrelated = reply(111)
    unrelated.reply_to_message.text = "Обычное сообщение"
    assert not await office.handle_reply(unrelated, OWNER, BOT)
    await bot.on_message(reply(owner=2))
    assert (await questions.questions_of("main", "order"))[0]["status"] == "open"
    await bot.on_message(reply())
    assert (await questions.questions_of("main", "order"))[0]["status"] == "answered"
    bot.save_event.assert_not_awaited()
    bot.ask_brain.assert_not_awaited()


async def test_unknown_delivery_does_not_replay_or_guess_another_question(sqlite_db):
    await ask()
    send = AsyncMock(side_effect=TimeoutError)
    assert await office.send_next(send, OWNER, BOT)
    assert not await office.send_next(send, OWNER, BOT)
    msg = reply(101)
    assert await office.handle_reply(msg, OWNER, BOT)
    msg.reply.assert_awaited_once()
    assert (await questions.questions_of("main", "order"))[0]["status"] == "open"


async def test_stale_reply_cannot_overwrite_dashboard_or_withdrawal(sqlite_db):
    a = await ask()
    b = await ask("other")
    send = AsyncMock(side_effect=[101,102])
    await office.send_next(send, OWNER, BOT)
    await office.send_next(send, OWNER, BOT)
    await questions.answer(room="main", task_id="order", qid=a["qid"], text="Из пульта")
    await questions.withdraw(**b)
    for mid in (101,102):
        stale = reply(mid)
        assert await office.handle_reply(stale, OWNER, BOT)
        assert "не изменена" in stale.reply.await_args.args[0]
    row = (await questions.questions_of("main", "order"))[0]
    assert [a["text"] for a in row["answers"]] == ["Из пульта"]
    assert not (await questions.questions_of("main", "other"))[0]["answers"]


async def test_release_bypass_and_ineligible_questions_do_not_notify(sqlite_db):
    row = await tasks.claim(room="main", task_id="deploy", agent="dot", lease_seconds=100)
    result = await questions.ask(room="main", task_id="deploy", agent="dot", fencing_token=row["fencing_token"],
                                 question="Можно выкатить изменения в прод?")
    assert result["standing_release_policy"] and "qid" not in result
    await ask("foreign", room="elsewhere")
    await questions.withdraw(**await ask())
    send = AsyncMock()
    assert not await office.send_next(send, OWNER, BOT)
    await ask("live")
    assert not await office.send_next(send, 0, BOT)
    send.assert_not_awaited()


async def test_positive_rejection_retries_only_open_questions(sqlite_db):
    q = await ask(text="С" * 4000)
    send = AsyncMock(side_effect=[ConnectionRefusedError(), 55])
    assert await office.send_next(send, OWNER, BOT)
    assert not await office.send_next(send, OWNER, BOT)
    async with get_session() as db:
        claim = await db.get(office.Item, (office.KIND, str(q["qid"])))
        claim.body = {**claim.body, "retry_at":"2000-01-01"}
    assert await office.send_next(send, OWNER, BOT)
    assert len(send.await_args.args[1]) <= 4096
    assert not await office.send_next(send, OWNER, BOT)
