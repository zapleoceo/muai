"""Duet and DOT are both silent, for example their laptops are off: the owner gets the question and unlocks the card."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office import pm_engine, question_handoff
from vera_shared.room import questions, tasks
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, T, OWNER, BOT = "main", "t", 7, 8
WINDOW = pm_engine.PRIVATE_WINDOW


async def _ask(**fields: object) -> int:
    claim = await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600)
    asked = await questions.ask(room=R, task_id=T, agent="claude", fencing_token=claim["fencing_token"],
                                question="Какой формат даты?")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        for key, value in fields.items():
            setattr(row, key, value)
        row.lease_until = utc_naive_now() - timedelta(minutes=1)
    return asked["qid"]


async def _pass(monkeypatch: pytest.MonkeyPatch, send: AsyncMock, at: datetime) -> bool:
    for module in (bot, question_handoff):
        monkeypatch.setattr(module, "utc_naive_now", lambda: at)
    return await bot.send_next(send, OWNER, BOT)


async def _requests() -> list[str]:
    async with get_session() as db:
        return list(await db.scalars(select(RoomMessageRow.message_id).where(RoomMessageRow.from_agent == pm_engine.PM)))


async def test_the_owner_gets_the_question_once_and_his_reply_unlocks_the_card(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    await _ask()
    send, start = AsyncMock(return_value=101), utc_naive_now()
    assert not await _pass(monkeypatch, send, start)  # Duet and DOT are asked
    assert not await _pass(monkeypatch, send, start + WINDOW)  # and asked again
    assert not await _pass(monkeypatch, send, start + 2 * WINDOW - timedelta(minutes=1))
    assert len(await _requests()) == 4
    with pytest.raises(TaskBusy, match="owner_question"):
        await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=600)

    assert await _pass(monkeypatch, send, start + 2 * WINDOW)
    for later in (timedelta(0), WINDOW, timedelta(hours=5)):
        assert not await _pass(monkeypatch, send, start + 2 * WINDOW + later)
    send.assert_awaited_once()
    assert len(await _requests()) == 4

    chat = NS(id=OWNER, type="private")
    sent = NS(chat=chat, message_id=101, from_user=NS(id=BOT), text=send.await_args.args[1])
    reply = NS(chat=chat, from_user=NS(id=OWNER), reply_to_message=sent, message_id=501, text="ДД.ММ", reply=AsyncMock())
    assert await bot.handle_reply(reply, OWNER, BOT)
    assert (await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=600))["status"] == "in_progress"


@pytest.mark.parametrize("fields", [{"personal": True}, {"personal": None, "project": "Семья"}])
async def test_a_personal_card_stays_with_duet_and_dot(sqlite_db, monkeypatch, fields):
    monkeypatch.setenv("PM_ENGINE", "off")
    await _ask(**fields)
    send, start = AsyncMock(return_value=101), utc_naive_now()
    for passed in range(5):
        assert not await _pass(monkeypatch, send, start + passed * WINDOW)
    assert len(await _requests()) == 4


async def test_an_answer_in_time_leaves_the_owner_alone(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid = await _ask()
    send, start = AsyncMock(return_value=101), utc_naive_now()
    for passed in range(2):
        assert not await _pass(monkeypatch, send, start + passed * WINDOW)
    await questions.answer(room=R, task_id=T, qid=qid, text="ДД.ММ", by="claude-duet")
    assert not await _pass(monkeypatch, send, start + 3 * WINDOW)
