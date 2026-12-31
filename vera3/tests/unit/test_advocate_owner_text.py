"""PM is off: the Advocate writes the plain text of a question, and Office wakes Duet for its request.

Neither of them may hold the question: without the text or without Duet the owner gets it at the same time.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from sqlalchemy import select
from vera_mcp import duet_wake
from vera_shared import duet_wake as target
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office import (
    advocate_text,
    agent_answer,
    owner_text,
    pm_engine,
    question_handoff,
)
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, T, OWNER, BOT = "main", "t", 7, 8
WINDOW = pm_engine.PRIVATE_WINDOW
ASKED = "Какой формат даты?"
TITLE = "Формат даты в отчёте"
TEXT = "В отчёте нужно выбрать формат даты. Какой взять: день и месяц или полную дату?"


@pytest.fixture(autouse=True)
def _pm_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PM_ENGINE", "off")
    monkeypatch.setattr(owner_text, "broker_enabled", lambda: True)


async def _ask() -> int:
    claim = await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600)
    asked = await questions.ask(room=R, task_id=T, agent="claude", fencing_token=claim["fencing_token"],
                                question=ASKED)
    async with get_session() as db:
        (await db.get(RoomTaskRow, (R, T))).lease_until = utc_naive_now() - timedelta(minutes=1)
    return asked["qid"]


async def _pass(monkeypatch: pytest.MonkeyPatch, send: AsyncMock, at: datetime) -> bool:
    for module in (bot, question_handoff):
        monkeypatch.setattr(module, "utc_naive_now", lambda: at)
    return await bot.send_next(send, OWNER, BOT)


async def _silence(monkeypatch: pytest.MonkeyPatch, send: AsyncMock) -> datetime:
    """Duet and DOT were asked twice and said nothing. Returns the moment when the question is for the owner."""
    start = utc_naive_now()
    for passed in range(2):
        assert not await _pass(monkeypatch, send, start + passed * WINDOW)
    return start + 2 * WINDOW


async def test_the_owner_reads_the_words_of_the_advocate(sqlite_db, monkeypatch):
    qid = await _ask()
    chat = AsyncMock(return_value=(f"{TITLE}\n\n{TEXT}", {}))
    monkeypatch.setattr(advocate_text, "chat_async", chat)
    send = AsyncMock(return_value=101)
    at = await _silence(monkeypatch, send)
    assert not await _pass(monkeypatch, send, at)  # the Advocate is asked for the text first
    chat.assert_not_awaited()
    assert await _pass(monkeypatch, send, at)
    plain = send.await_args.args[1]
    assert plain.startswith(f"Вопрос Офиса №{qid} · {TITLE}\n\n{TEXT}\n\nОтветьте на это сообщение.")
    assert ASKED not in plain
    system, draft = (message["content"] for message in chat.await_args.args[0])
    assert system.startswith(advocate_text.outgoing_editor.STYLE) and ASKED in draft
    assert chat.await_args.kwargs["agent"] == "outgoing-editor"
    assert not await _pass(monkeypatch, send, at + WINDOW)
    chat.assert_awaited_once()
    send.assert_awaited_once()
    async with get_session() as db:  # the executor keeps his own question
        assert (await db.get(RoomTaskQuestionRow, qid)).question == ASKED


@pytest.mark.parametrize("answer", [OSError("down"), ("Только заголовок", {}), (f"{TITLE}\n\n" + "а" * 901, {}),
                                    (f"{TITLE}\n\nКарточка t ждёт ответа.", {})])
async def test_a_question_without_the_words_of_the_advocate_is_not_lost(sqlite_db, monkeypatch, answer):
    await _ask()
    failed = isinstance(answer, Exception)
    chat = AsyncMock(side_effect=answer if failed else None, return_value=None if failed else answer)
    monkeypatch.setattr(advocate_text, "chat_async", chat)
    send = AsyncMock(return_value=101)
    at = await _silence(monkeypatch, send)
    assert not await _pass(monkeypatch, send, at)
    assert await _pass(monkeypatch, send, at)
    assert ASKED in send.await_args.args[1]
    assert not await _pass(monkeypatch, send, at + WINDOW)
    chat.assert_awaited_once()  # one call per question, a refusal is not repeated


async def test_a_call_that_never_ended_holds_the_question_for_the_wait_only(sqlite_db, monkeypatch):
    qid = await _ask()
    send = AsyncMock(return_value=101)
    at = await _silence(monkeypatch, send)
    assert not await _pass(monkeypatch, send, at)
    async with get_session() as db:  # the bot stopped after it had marked the call
        item = await db.get(Item, (owner_text.KIND, str(qid)))
        item.body = {**item.body, advocate_text.STARTED: at.isoformat()}
    chat = AsyncMock()
    monkeypatch.setattr(advocate_text, "chat_async", chat)
    assert not await _pass(monkeypatch, send, at + owner_text.WAIT - timedelta(seconds=1))
    assert await _pass(monkeypatch, send, at + owner_text.WAIT + timedelta(seconds=1))
    assert ASKED in send.await_args.args[1]
    chat.assert_not_awaited()


async def test_without_the_broker_the_question_goes_out_at_once(sqlite_db, monkeypatch):
    monkeypatch.setattr(owner_text, "broker_enabled", lambda: False)
    await _ask()
    send = AsyncMock(return_value=101)
    assert await _pass(monkeypatch, send, await _silence(monkeypatch, send))
    assert ASKED in send.await_args.args[1]


@pytest.mark.parametrize("status", [200, 400])
async def test_duet_is_woken_once_and_her_silence_changes_nothing(sqlite_db, monkeypatch, status):
    """400: the routine is paused. The owner gets the question at the same time either way."""
    monkeypatch.setattr(owner_text, "broker_enabled", lambda: False)
    fire = AsyncMock(return_value=status)
    setting = target.WakeSetting(target.WakeTarget("claude-duet", "trig_01ABC", "synthetic"), "server")
    monkeypatch.setattr(target, "fire", fire)
    monkeypatch.setattr(target, "current_setting", AsyncMock(return_value=setting))
    qid = await _ask()
    await duet_wake.wake_for_question()
    assert not duet_wake._pending  # nobody was asked yet
    send, start = AsyncMock(return_value=101), utc_naive_now()
    assert not await _pass(monkeypatch, send, start)
    assert not await _pass(monkeypatch, send, start + WINDOW)  # the repeat does not call again
    for _ in range(3):
        await duet_wake.wake_for_question()
        await asyncio.gather(*duet_wake._pending)
    [call] = fire.await_args_list
    async with get_session() as db:
        asked = await db.scalar(select(RoomMessageRow.id).where(
            RoomMessageRow.message_id == pm_engine.request_id(qid, "claude-duet")))
    assert str(asked) in call.args[1] and ASKED not in call.args[1]
    assert await _pass(monkeypatch, send, start + 2 * WINDOW)
    send.assert_awaited_once()


async def test_a_refusal_says_that_the_owner_gets_the_question_anyway():
    minutes = int(2 * WINDOW.total_seconds() // 60)
    assert f"сам уходит владельцу в Telegram через {minutes} минут" in agent_answer.REFUSED
    for text in (agent_answer.UNVERIFIED, agent_answer.ANOTHER):
        assert "уйдёт владельцу сам по сроку" in text
