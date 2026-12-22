"""An answer of PM continues the work and is never read as a decision of the owner."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import activity, writer_kind
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskRow,
)
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office import pm_engine
from vera_shared.room import owner_block, question_view, questions, tasks
from vera_shared.room.answer_requeue import ANSWERED_PRIORITY
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help import hold

pytestmark = pytest.mark.asyncio
R, T = "main", "t"


async def _ask(text="Какой формат даты?", *, expired=True, **fields):
    claim = await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600)
    asked = await questions.ask(room=R, task_id=T, agent="claude", fencing_token=claim["fencing_token"], question=text)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        for key, value in ({"priority": 2, "auto_pickup": False} | fields).items():
            setattr(row, key, value)
        if expired:
            row.lease_until = utc_naive_now() - timedelta(minutes=1)
    return asked["qid"]


async def _answer(qid, by, text="ДД.ММ"):
    return await questions.answer(room=R, task_id=T, qid=qid, text=text, by=by)


async def _all(model):
    async with get_session() as db:
        return list(await db.scalars(select(model)))


async def test_pm_returns_the_card_without_the_rights_of_the_owner(sqlite_db):
    await _answer(await _ask(), "pm")
    row, = await _all(RoomTaskRow)
    assert row.status == "open" and row.priority == 2 and not row.auto_pickup
    back, = [e for e in await _all(RoomTaskEventRow) if (e.data or {}).get("requeue")]
    assert back.data["requeue"] == owner_block.PM_REQUEUE and back.text.startswith("PM ответил")
    answered, = [e for e in await _all(RoomTaskEventRow) if e.kind == "answered"]
    assert answered.agent == "pm" and answered.source_kind == "service"
    note = (await _all(RoomMessageRow))[-1]
    assert "не согласие владельца" in note.body and note.from_agent == "pm"
    async with get_session() as db:
        assert await db.scalar(select(owner_block.answer_requeued(RoomTaskRow.room, RoomTaskRow.task_id)))
        assert question_view.only_pm_answered(await question_view.list_questions(db, R, T))


async def test_the_owner_still_raises_the_card(sqlite_db):
    await _answer(await _ask(), "owner")
    row, = await _all(RoomTaskRow)
    assert row.priority == ANSWERED_PRIORITY and row.auto_pickup


async def test_pm_does_not_lift_a_wait_for_the_owner(sqlite_db):
    until = utc_naive_now() + timedelta(hours=1)
    qid = await _ask(waiting_decision_owner="owner", waiting_reason="выбор", waiting_until=until)
    await _answer(qid, "pm")
    row, = await _all(RoomTaskRow)
    assert row.status == "blocked" and row.waiting_decision_owner == "owner" and row.waiting_until == until
    assert not [e for e in await _all(RoomTaskEventRow) if (e.data or {}).get("requeue")]


async def test_the_same_words_of_the_owner_are_a_new_answer(sqlite_db):
    qid = await _ask()
    for by in ("pm", "pm", "owner", "owner", "pm"):
        await _answer(qid, by)
    assert [a.answered_by for a in await _all(RoomTaskAnswerRow)] == ["pm", "owner"]
    async with get_session() as db:
        assert not question_view.only_pm_answered(await question_view.list_questions(db, R, T))


@pytest.mark.parametrize("by,lifted", [("pm", False), ("owner", True)])
async def test_only_the_owner_confirms_a_voice_task(sqlite_db, by, lifted):
    qid = await _ask()
    async with get_session() as db:
        (await db.get(Question, qid)).asked_by = hold.AGENT
        db.add(RoomTaskAnswerRow(qid=qid, text="да", answered_by=by))
    assert await hold.lift_hold(R, T, "Сделать") is lifted


async def test_the_feed_names_pm_and_does_not_count_it_as_an_executor(sqlite_db):
    assert "pm" in writer_kind.NOT_EXECUTORS
    assert activity.LABELS["answered"] == "Владелец ответил" and activity.PM_ANSWERED == "PM ответил"


async def _old(qid, minutes):
    async with get_session() as db:
        (await db.get(Question, qid)).asked_at = utc_naive_now() - timedelta(minutes=minutes)


async def _mark(qid, state, **body):
    async with get_session() as db:
        await db.merge(Item(kind=pm_engine.MARK, id=str(qid), body={"state": state, **body}))


async def _sent():
    return await bot.send_next(AsyncMock(return_value=5), 7, 8)


async def test_with_off_the_bot_sends_at_once_and_ignores_marks(sqlite_db, monkeypatch):
    monkeypatch.delenv("PM_ENGINE", raising=False)
    await _mark(await _ask(), "pm")
    assert await _sent()


@pytest.mark.parametrize("state", [None, "pm"])
async def test_with_on_pm_has_three_minutes(sqlite_db, monkeypatch, state):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask()
    if state:
        await _mark(qid, state)
    assert not await _sent()
    await _old(qid, 4)
    assert await _sent()


async def test_with_on_a_passed_question_goes_at_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    await _mark(await _ask(), "owner")
    assert await _sent()


async def test_a_private_question_waits_ten_minutes_by_the_stored_deadline(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid, now = await _ask(), utc_naive_now()
    await _old(qid, 9)
    await _mark(qid, "private", until=pm_engine.private_until(now))
    assert pm_engine.private_until(now) == (now + timedelta(minutes=10)).isoformat(timespec="seconds")
    assert not await _sent()
    await _mark(qid, "private", until=(now - timedelta(seconds=1)).isoformat(timespec="seconds"))
    assert await _sent()
