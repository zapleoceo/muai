"""The owner gets a question in plain words, and PM takes its question back when it is settled."""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import pm_blocks, pm_owner_text, pm_withdraw
from dashboard.console.department import roles
from question_kit import for_the_owner
from sqlalchemy import select
from test_pm_blocks import (  # noqa: F401 — the fixture
    _block,
    _event,
    _reply,
    _row,
    engine,
)
from test_pm_server_role import _finish, _run
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import owner_text
from vera_shared.room.messages import add_message
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
OWNER, BOT = 7, 8
BEER = ("Три инструмента выданы и проверены, канал одобрен, но карточка без исполнителя: защищённую настройку ограниченного "
        "Telegram-подключения должен выполнить оператор. По какому правилу назначать уполномоченного оператора и передавать "
        "ему такую настройку, сохраняя автопост OFF до личной пробы владельца?")
WIKI = ("Каков штатный порядок назначения уполномоченного оператора Hub для настройки секрета и включения существующего Wiki "
        "upstream 17 без расширения ACL и переноса сведений между vera и muai?")
PLAIN = {BEER: ("Дайджест о пиве в Telegram", "Помощник готов публиковать дайджест, но не подключён к вашему Telegram. Подключить его? "
                "Если нет, дайджест выходить не будет."),
         WIKI: ("Личные заметки в Wiki", "Доступ к заметкам для помощников готов, но выключен. Включить? Если нет, они останутся "
                "только на сайте.")}


async def _asked(events, question, key="t"):
    await _block(key)
    await _finish(await _run(await _event(events, key), _reply("question", text=question)))
    await for_the_owner()
    async with get_session() as db:
        return await db.scalar(select(RoomTaskQuestionRow.qid).where(RoomTaskQuestionRow.task_id == key))


def _of(events, kind):
    return [event for (found, _), event in events.items() if found == kind]


async def _written(events, answer):
    await pm_owner_text.intake()
    event, = _of(events, pm_owner_text.TEXT)
    return event, await _run(event, answer)


def _json(title, text):
    return json.dumps({"title": title, "text": text}, ensure_ascii=False)


@pytest.mark.parametrize("question", [BEER, WIKI])
async def test_the_owner_reads_the_words_of_pm(sqlite_db, engine, question):  # noqa: F811
    qid = await _asked(engine, question)
    send = AsyncMock(return_value=101)
    assert not await bot.send_next(send, OWNER, BOT)  # PM is asked for the text first
    title, text = PLAIN[question]
    event, step = await _written(engine, _json(title, text))
    request = await pm_owner_text.prepare(event)
    assert question in request.messages[1]["content"]
    await _finish(step)
    assert await bot.send_next(send, OWNER, BOT)
    plain = send.await_args.args[1]
    assert plain.startswith(f"Вопрос Офиса №{qid} · {title}\n\n{text}\n\nОтветьте на это сообщение.")
    assert "оператор" not in plain and "upstream" not in plain and "Дуэт" not in plain
    async with get_session() as db:  # the executor keeps his own question
        assert (await db.get(RoomTaskQuestionRow, qid)).question == question


@pytest.mark.parametrize("why", ["late", "failed", "quota"])
async def test_a_question_without_the_text_is_not_lost(sqlite_db, engine, monkeypatch, why):  # noqa: F811
    await _asked(engine, WIKI)
    send = AsyncMock(return_value=101)
    assert not await bot.send_next(send, OWNER, BOT)
    assert not await bot.send_next(send, OWNER, BOT)
    await pm_owner_text.intake()
    event, = _of(engine, pm_owner_text.TEXT)
    if why == "late":
        later = utc_naive_now() + owner_text.WAIT + timedelta(seconds=1)
        monkeypatch.setattr(bot, "utc_naive_now", lambda: later)
    elif why == "failed":
        assert isinstance(await _run(event, "{}"), roles.Again)
        await _finish(await pm_owner_text.prepare(event | {"failures": pm_owner_text.FAILURES}))
    else:
        await _finish(await pm_owner_text.on_quota(event, ""))
    assert await bot.send_next(send, OWNER, BOT)
    assert WIKI in send.await_args.args[1] and "Сборка" in send.await_args.args[1]


async def test_a_long_text_or_a_code_of_the_card_is_written_again(sqlite_db, engine):  # noqa: F811
    await _asked(engine, BEER, "muai-beer-20261229")
    assert not await bot.send_next(AsyncMock(), OWNER, BOT)
    _, step = await _written(engine, _json("Дайджест", "Карточка muai-beer-20261229 ждёт. Включить?"))
    assert isinstance(step, roles.Again)
    event, = _of(engine, pm_owner_text.TEXT)
    assert isinstance(await _run(event, _json("Дайджест", "а" * 901)), roles.Again)


async def _said(text, agent="dot", key="t"):
    async with get_session() as db:
        row = await add_message(db, room="main", message_id=f"m-{text[:9]}", from_agent=agent, task_id=key, status="info", body=text)
        await db.flush()
        return row.id if row is not None else None


async def _closed():
    async with get_session() as db:
        return await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "question_closed"))


@pytest.mark.parametrize("personal", [False, True])
async def test_pm_takes_a_settled_question_back(sqlite_db, engine, personal):  # noqa: F811
    qid = await _asked(engine, WIKI)
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "t"))
        task.personal = personal
    await pm_withdraw.intake()
    assert not _of(engine, pm_withdraw.WITHDRAW)  # nothing new on the card
    await _said("Wiki включена, каталог отвечает.", agent="owner")
    await pm_withdraw.intake()
    event, = _of(engine, pm_withdraw.WITHDRAW)
    fact, = json.loads((await pm_withdraw.prepare(event)).messages[1]["content"])["facts"]
    invented = await _run(event, json.dumps({"kind": "settled", "ref": "0", "text": "Готово."}))
    assert isinstance(invented, roles.Again)
    await _finish(await _run(event, json.dumps({"kind": "settled", "ref": fact["id"], "text": "Wiki уже включена."})))
    async with get_session() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "withdrawn"
    note = await _closed()
    assert note.agent == "pm" and f"Вопрос №{qid} отозван PM, причина: Wiki уже включена." in note.text
    assert "не ответ владельца" in note.text and note.data["source"] == int(fact["id"])
    assert (await _row()).status == "open"
    assert not await bot.send_next(AsyncMock(), OWNER, BOT)


async def test_an_open_discussion_keeps_the_question(sqlite_db, engine):  # noqa: F811
    qid = await _asked(engine, BEER)
    await _said("Проверяю доступ, ответа пока нет.")
    await pm_withdraw.intake()
    event, = _of(engine, pm_withdraw.WITHDRAW)
    await _finish(await _run(event, json.dumps({"kind": "open"})))
    async with get_session() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "open"
    assert await _closed() is None


async def test_a_closed_card_takes_the_question_of_pm_with_it(sqlite_db, engine):  # noqa: F811
    qid = await _asked(engine, BEER)
    async with get_session() as db:
        row = await db.get(pm_blocks.Task, ("main", "t"))
        row.status = "cancelled"
    await pm_withdraw.intake()
    async with get_session() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "withdrawn"
    assert "карточка закрыта" in (await _closed()).text
