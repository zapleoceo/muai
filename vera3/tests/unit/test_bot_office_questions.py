"""Real Room transactions and synthetic Telegram messages. No Telegram network calls."""
from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from html import unescape
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bot_telegram import bot, brain, office_followup
from bot_telegram import office_questions as office
from question_kit import for_the_owner
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import messages, questions, task_queue, tasks, watchdog
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import VERA_BOT
from vera_shared.voice_help.send_policy import REPEAT_NOTE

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
    await for_the_owner()  # who gets a question is checked in test_pm_answers
    return {**key, "qid": question["qid"]}


async def test_concise_question_has_unambiguous_link_and_cannot_replay(sqlite_db):
    prompt = "Выберите вариант. " + "подробности " * 250 + "Какой подходит?"
    info = await ask("plan:1", text=prompt)
    retry = await questions.ask(**{k: v for k, v in info.items() if k != "qid"}, question=prompt)
    assert retry["qid"] == info["qid"]
    sender = AsyncMock(return_value=113)
    assert await office.send_next(sender, OWNER, BOT)
    html, plain = sender.await_args.args
    assert '<a href="https://my.zapleo.com/#task:main:plan%3A1">№' in html
    assert "Карточка задачи" not in html
    assert len(plain) < 3400 and "Выберите вариант." in plain and "Полностью вопрос в карточке." in plain
    assert plain.endswith("https://my.zapleo.com/#task:main:plan%3A1")
    async with get_session() as db:
        claim = await db.get(office.Item, (office.KIND, str(info["qid"])))
        claim.body = {**claim.body, "retry_at": "2000-01-01"}
    assert not await office.send_next(sender, OWNER, BOT)
    sender.assert_awaited_once()


async def test_original_mail_link_is_delivery_only_and_replies_still_work(sqlite_db):
    from vera_shared.db.models import EventRow
    from vera_shared.timeutil import utc_naive_now

    async with get_session() as db:
        db.add(EventRow(id=38, source="gmail", account="owner@example.invalid",
                        source_event_id="abcdef1234567890", occurred_at=utc_naive_now(), triage_status="done"))
    await tasks.open_task(room="main", task_id="vera-inbox-38", agent="office_dashboard", title="Письмо",
                          paths=None, project="Vera")
    asked = await ask("vera-inbox-38")
    sender = AsyncMock(return_value=101)
    assert await office.send_next(sender, OWNER, BOT)
    for message in sender.await_args.args:
        assert "https://my.zapleo.com/#task:main:vera-inbox-38" in message
        assert "https://mail.google.com/mail/?authuser=owner%40example.invalid#all/abcdef1234567890" in message
    async with get_session() as db:
        receipt = await db.get(office.Item, (office.KIND, str(asked["qid"])))
        assert "example.invalid" not in str(receipt.body)
    assert await office.handle_reply(reply(), OWNER, BOT)
    assert (await questions.questions_of("main", "vera-inbox-38"))[0]["status"] == "answered"


async def test_multiple_questions_out_of_order_and_ack(sqlite_db):
    first = await ask()
    second = (await questions.ask(room="main", task_id="order", agent="dot",
                                  fencing_token=first["fencing_token"], question="Когда?"))["qid"]
    await for_the_owner()
    other = await ask("billing", agent="claude")
    sender = AsyncMock(side_effect=[101, 102, 103])
    for _ in range(3):
        assert await office.send_next(sender, OWNER, BOT)
    assert not await office.send_next(sender, OWNER, BOT)
    html, plain = sender.await_args_list[0].args
    assert "&lt;домен&gt; &amp;" in html and "dot" not in plain
    assert plain.endswith("https://my.zapleo.com/#task:main:order")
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
    assert "reply_markup" not in send.await_args.kwargs  # the chat must not open in reply mode
    assert send.await_args.kwargs["link_preview_options"].is_disabled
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


async def test_unknown_delivery_waits_and_does_not_guess_another_question(sqlite_db):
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
    assert len(send.await_args.args[1]) <= 3400
    assert not await office.send_next(send, OWNER, BOT)


@pytest.mark.parametrize("case", ["new", "refused", "reminder"])
async def test_a_bot_with_an_old_read_sends_nothing(sqlite_db, monkeypatch, case):
    """The second bot reads the question, then the first one does its whole pass, then the second one goes on."""
    q = await ask()
    first, second = AsyncMock(return_value=55), AsyncMock(return_value=56)
    if case != "new":
        await office.send_next(AsyncMock(side_effect=[ConnectionRefusedError() if case == "refused" else 54]), OWNER, BOT)
        async with get_session() as db:
            claim = await db.get(office.Item, (office.KIND, str(q["qid"])))
            claim.body = {**claim.body, **({"retry_at": "2000-01-01"} if case == "refused" else {})}
            (await db.get(RoomTaskRow, ("main", "order"))).project = "muai"
            if case == "reminder":
                claim.body = {**claim.body, "at": PAST}
    execute, passes = AsyncSession.execute, []

    async def slow(self, statement, *args, **kwargs):
        result = await execute(self, statement, *args, **kwargs)
        columns = [c["name"] for c in getattr(statement, "column_descriptions", [])]
        if not passes and columns[:3] == ["RoomTaskQuestionRow", "RoomTaskRow", "ConsoleStudioItemRow"]:
            rows = result.freeze()
            if rows().first():
                passes.append(None)
                passes[0] = await office.send_next(first, OWNER, BOT)
            return rows()
        return result

    monkeypatch.setattr(AsyncSession, "execute", slow)
    assert not await office.send_next(second, OWNER, BOT)
    assert passes == [True] and first.await_count == 1 and not second.await_count
    assert not await office.send_next(second, OWNER, BOT)
    async with get_session() as db:
        assert (await db.get(office.Item, (office.KIND, str(q["qid"])))).body["message_id"] == 55


async def test_second_answer_then_clarification_after_ack_and_old_replay(sqlite_db):
    first = await ask()
    await office.send_next(AsyncMock(return_value=101), OWNER, BOT)
    one, two = reply(), reply(text="Дополнение", update=502)
    for msg in (one, two, one, two):
        assert await office.handle_reply(msg, OWNER, BOT)
    row = (await questions.questions_of("main", "order"))[0]
    assert [a["text"] for a in row["answers"]] == ["Первый ответ", "Дополнение"]
    await questions.ack(**first)
    later = reply(text="Ещё одно уточнение", update=503)
    for _ in range(2):
        assert await office.handle_reply(later, OWNER, BOT)
    for msg in (one, two, later):
        msg.reply.assert_awaited_once()
    notes = [m for m in await messages.history(room="main", limit=10) if m["from"] == "owner"]
    assert len(notes) == 3 and all(m["task_id"] == "order" for m in notes)
    assert (await questions.questions_of("main", "order"))[0]["status"] == "acked"


async def test_private_reply_to_sent_report_is_a_single_note_on_done(sqlite_db, monkeypatch):
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="closed", created_by="test", status="done"))
    lookup = AsyncMock(return_value="closed")
    monkeypatch.setattr(office_followup, "_notice", lookup)
    monkeypatch.setattr(bot, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot, "ask_brain", AsyncMock())
    monkeypatch.setattr(bot, "save_event", AsyncMock())
    for msg in (reply(owner=2), reply(sender=3), reply(chat=4), reply(kind="group")):
        assert not await office.handle_reply(msg, OWNER, BOT)
    lookup.assert_not_awaited()
    msg = reply(321, "Добавить проверку")
    msg.reply_to_message.text = "Произвольный формат"
    for _ in range(2):
        await bot.on_message(msg)
    assert lookup.await_args.args[1] == 321
    msg.reply.assert_awaited_once()
    assert "закрыта" in msg.reply.await_args.args[0]
    bot.ask_brain.assert_not_awaited()
    bot.save_event.assert_not_awaited()
    [note] = await messages.history(room="main", limit=10)
    assert note["task_id"] == "closed" and "Добавить проверку" in note["body"]
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "closed"))).status == "done"
        receipt = await db.get(office.Item, (office_followup.UPDATE, note["message_id"].removeprefix("tg-followup-")))
        assert receipt.body["reply_to_msg_id"] == 321


async def test_free_message_saves_reply_chain_and_bot_role(monkeypatch):
    monkeypatch.setattr(bot, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot, "ask_brain", AsyncMock(return_value=brain.BrainAnswer("Ответ", "test", 0, 0, 0)))
    post = AsyncMock(return_value=NS(status_code=200))
    monkeypatch.setattr(brain.httpx.AsyncClient, "post", post)
    msg = reply(103, "Сверь срок", sender=OWNER)
    msg.date = msg.forward_origin = None
    msg.reply.return_value = NS(edit_text=AsyncMock(return_value=NS(message_id=502)))
    await bot.on_message(msg)
    user, vera = (c.kwargs["json"]["metadata"] for c in post.await_args_list)
    assert user["private"] and user["role"] == "user" and user["reply_to_msg_id"] == 103
    assert vera["role"] == "vera" and vera["reply_to_msg_id"] == 501


async def test_reply_to_visible_number_after_ambiguous_delivery(sqlite_db):
    await ask()
    send = AsyncMock(side_effect=TimeoutError)
    assert await office.send_next(send, OWNER, BOT)
    message = reply()
    message.reply_to_message.text = unescape(re.sub(r"</?(?:a|b)(?: [^>]+)?>", "", send.await_args.args[0]))
    assert await office.handle_reply(message, OWNER, BOT)
    assert (await questions.questions_of("main", "order"))[0]["status"] == "answered"


async def test_question_open_for_a_day_gets_one_reminder(sqlite_db):
    asked = {project: await ask(project) for project in ("muai", "Vera")}
    sender = AsyncMock(side_effect=[101, 102, 103])
    assert await office.send_next(sender, OWNER, BOT) and await office.send_next(sender, OWNER, BOT)
    assert not await office.send_next(sender, OWNER, BOT)
    async with get_session() as db:
        for project, info in asked.items():
            (await db.get(RoomTaskRow, ("main", project))).project = project
            claim = await db.get(office.Item, (office.KIND, str(info["qid"])))
            claim.body = {**claim.body, "at": PAST}
    assert await office.send_next(sender, OWNER, BOT)
    assert not await office.send_next(sender, OWNER, BOT)
    _, plain = sender.await_args.args
    assert plain.startswith(f"Вопрос Офиса №{asked['muai']['qid']} ") and "Напоминание" in plain
    assert await office.handle_reply(reply(103, "Готово"), OWNER, BOT)
    assert (await questions.questions_of("main", "muai"))[0]["status"] == "answered"


async def receipt_of(qid):
    async with get_session() as db:
        return dict((await db.get(office.Item, (office.KIND, str(qid)))).body)


async def patch_receipt(qid, **fields):
    async with get_session() as db:
        item = await db.get(office.Item, (office.KIND, str(qid)))
        item.body = {k: v for k, v in {**item.body, **fields}.items() if v is not None}


PAST = "2000-01-01T00:00:00"


async def test_unknown_question_is_repeated_once_and_both_messages_take_an_answer(sqlite_db):
    asked = await ask()
    lost = AsyncMock(side_effect=TimeoutError)
    assert await office.send_next(lost, OWNER, BOT)
    await patch_receipt(asked["qid"], repeat_at=PAST)
    send = AsyncMock(return_value=102)
    assert await office.send_next(send, OWNER, BOT)
    first, again = lost.await_args.args[1], send.await_args.args[1]
    assert REPEAT_NOTE not in first and again.partition("\n\n")[2].startswith(REPEAT_NOTE)
    assert not await office.send_next(send, OWNER, BOT)
    early = reply(101, "Ответ на первое")
    early.reply_to_message.text = first
    assert await office.handle_reply(early, OWNER, BOT)
    row = (await questions.questions_of("main", "order"))[0]
    assert [a["text"] for a in row["answers"]] == ["Ответ на первое"]
    assert (await receipt_of(asked["qid"]))["message_id"] == 102


async def test_second_unknown_outcome_is_the_last_one(sqlite_db):
    asked = await ask()
    lost = AsyncMock(side_effect=TimeoutError)
    for _ in range(3):
        await office.send_next(lost, OWNER, BOT)
        if "repeat_at" in await receipt_of(asked["qid"]):
            await patch_receipt(asked["qid"], repeat_at=PAST)
    assert lost.await_count == 2 and (await receipt_of(asked["qid"]))["state"] == "unknown"


@pytest.mark.parametrize(("claimed_ago", "sent"), [
    (timedelta(minutes=1), 0), (timedelta(minutes=6), 1), (timedelta(hours=25), 1), (timedelta(days=7, minutes=1), 0)])
async def test_a_claim_left_by_a_stopped_bot_is_settled_by_its_age(sqlite_db, claimed_ago, sent):
    asked = await ask()
    with pytest.raises(asyncio.CancelledError):
        await office.send_next(AsyncMock(side_effect=asyncio.CancelledError), OWNER, BOT)
    assert (await receipt_of(asked["qid"]))["state"] == "sending"
    await patch_receipt(asked["qid"], claimed_at=(utc_naive_now() - claimed_ago).isoformat())
    send = AsyncMock(return_value=103)
    for _ in range(2):
        await office.send_next(send, OWNER, BOT)
    assert send.await_count == sent


async def test_unknown_receipts_of_the_old_version_are_not_resent(sqlite_db):
    asked = await ask()
    await office.send_next(AsyncMock(side_effect=TimeoutError), OWNER, BOT)
    await patch_receipt(asked["qid"], repeat_at=None, claimed_at=None)
    send = AsyncMock(return_value=104)
    assert not await office.send_next(send, OWNER, BOT)
    send.assert_not_awaited()


@pytest.mark.parametrize("accepted", [False, True])
async def test_a_question_seen_in_the_chat_is_not_repeated(sqlite_db, accepted):
    asked = await ask()
    sender = AsyncMock(return_value=101) if accepted else AsyncMock(side_effect=TimeoutError)
    await office.send_next(sender, OWNER, BOT)
    pending = await receipt_of(asked["qid"])
    assert pending["state"] == ("sent" if accepted else "unknown")
    assert "chat_message_id" not in pending
    now = utc_naive_now()
    visible = re.sub(r"</?[^>]+>", "", sender.await_args.args[0])
    async with get_session() as db:
        db.add(EventRow(source="telegram", source_event_id="m1", occurred_at=now, received_at=now,
                        content_text=f"Vera\n---\n{unescape(visible)}",
                        metadata_={"direction": "received", "chat_kind": "private",
                                   "sender_username": VERA_BOT, "msg_id": 9001}))
    if not accepted:
        await patch_receipt(asked["qid"], repeat_at=PAST)
    send = AsyncMock(return_value=105)
    assert not await office.send_next(send, OWNER, BOT)
    body = await receipt_of(asked["qid"])
    assert body["state"] == "sent" and body["chat_message_id"] == 9001
    assert body.get("message_id") == (101 if accepted else None)
    if not accepted:
        async with get_session() as db:
            task = await db.get(RoomTaskRow, ("main", "order"))
            task.lease_until = now - timedelta(seconds=1)
    late = reply(9001)
    late.reply_to_message.text = unescape(visible)
    assert await office.handle_reply(late, OWNER, BOT)
    assert await office.handle_reply(late, OWNER, BOT)
    late.reply.assert_awaited_once()
    assert (await receipt_of(asked["qid"])).get("message_id") == (101 if accepted else None)
    if accepted:
        async with get_session() as db:
            task = await db.get(RoomTaskRow, ("main", "order"))
            assert task.lease_holder == "dot"
            task.lease_until = now - timedelta(seconds=1)
        await watchdog.run_once(utc_naive_now())
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "order"))
        assert task.status == "open" and not task.lease_holder
    picked = await task_queue.next_task(room="main", agent="codex", project=None, lease_seconds=60,
                                        session=None, account=None)
    assert picked["task_id"] == "order"
    assert [a["text"] for a in picked["answered_questions"][0]["answers"]] == [late.text]


async def test_a_receipt_after_the_claim_was_given_up_still_counts(sqlite_db):
    asked = await ask()
    await office.send_next(AsyncMock(side_effect=TimeoutError), OWNER, BOT)
    await office.settle(office.KIND, str(asked["qid"]), OWNER, BOT, 106, None)
    body = await receipt_of(asked["qid"])
    assert (body["state"], body["message_id"]) == ("sent", 106) and "repeat_at" not in body


async def test_question_and_its_reminder_come_at_any_hour_once(sqlite_db, owner_night):
    asked = await ask("muai")
    sender = AsyncMock(side_effect=[101, 102])
    assert await office.send_next(sender, OWNER, BOT) and not await office.send_next(sender, OWNER, BOT)
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "muai"))).project = "muai"
    await patch_receipt(asked["qid"], at=(owner_night - office.REMIND_AFTER).isoformat())
    assert await office.send_next(sender, OWNER, BOT) and not await office.send_next(sender, OWNER, BOT)
    assert "Напоминание" in sender.await_args.args[1]
