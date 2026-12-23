"""An answer of PM continues the work and is never read as a decision of the owner."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import activity, writer_kind
from dashboard.console.queue_view import board_view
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
from vera_shared.room.answer_requeue import ANSWERED_PRIORITY, requeue_after_answer
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_fields import ASSIGNED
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
    back, = (e for e in await _all(RoomTaskEventRow) if (e.data or {}).get("requeue"))
    assert back.data["requeue"] == owner_block.PM_REQUEUE and back.text.startswith("PM ответил")
    answered, = (e for e in await _all(RoomTaskEventRow) if e.kind == "answered")
    assert answered.agent == "pm" and answered.source_kind == "service"
    note = (await _all(RoomMessageRow))[-1]
    assert "не согласие владельца" in note.body and note.from_agent == "pm"
    async with get_session() as db:
        assert await db.scalar(select(owner_block.answer_requeued(RoomTaskRow.room, RoomTaskRow.task_id)))
        assert question_view.answered_instead(await question_view.list_questions(db, R, T)) == "PM"


@pytest.mark.parametrize("by", ["pm", "claude-duet"])
@pytest.mark.parametrize("fields,free", [
    ({"project": "muai"}, True), ({"project": "vera"}, False),
    ({"project": "muai", "responsible": "claude-1", "waiting_reason": ASSIGNED}, False)])
async def test_a_muai_card_is_free_after_the_answer_unless_the_owner_assigned_it(sqlite_db, by, fields, free):
    await _answer(await _ask(**fields), by)
    row, = await _all(RoomTaskRow)
    assert row.status == "open" and row.priority == 2 and row.auto_pickup == free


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
        assert not question_view.answered_instead(await question_view.list_questions(db, R, T))


@pytest.mark.parametrize("asked", [hold.UNCERTAIN_QUESTION, "Какой отчёт?"])
@pytest.mark.parametrize("by,lifted", [("pm", False), ("claude-duet", False), ("owner", True)])
async def test_only_the_owner_confirms_a_voice_task(sqlite_db, by, lifted, asked):
    qid = await _ask()
    async with get_session() as db:
        question = await db.get(Question, qid)
        question.asked_by, question.question, question.status = hold.AGENT, asked, "answered"
        db.add(RoomTaskAnswerRow(qid=qid, text="да", answered_by=by))
    step = hold.lift_hold(R, T, "Сделать") if asked == hold.UNCERTAIN_QUESTION else hold.take_details(R, T)
    assert await step is lifted


@pytest.mark.parametrize("by,label", [("pm", "PM ответил"), ("claude-duet", "claude-duet ответил"),
                                      ("owner", "Владелец ответил"), ("dot-attested", "Владелец ответил")])
def test_the_feed_names_who_answered(by, label):
    assert activity._label("answered", by) == label and activity._label("done", by) == activity.LABELS["done"]
    assert "pm" in writer_kind.NOT_EXECUTORS


async def test_an_agent_answer_follows_the_rules_of_pm(sqlite_db):
    qid = await _ask()
    await _answer(qid, "claude-duet")
    row, = await _all(RoomTaskRow)
    assert row.status == "open" and row.priority == 2 and not row.auto_pickup
    answered, = (e for e in await _all(RoomTaskEventRow) if e.kind == "answered")
    assert answered.agent == "claude-duet" and answered.source_kind == "agent"
    assert "не согласие владельца" in (await _all(RoomMessageRow))[-1].body
    with pytest.raises(questions.QuestionState):
        await _answer(qid, "dot", "Иначе")
    await _answer(qid, "owner")  # the same words, now a decision
    assert [a.answered_by for a in await _all(RoomTaskAnswerRow)] == ["claude-duet", "owner"]
    assert (await _all(RoomTaskRow))[0].priority == ANSWERED_PRIORITY


@pytest.mark.parametrize("by,priority", [("pm", 2), ("claude-duet", 2), ("owner", ANSWERED_PRIORITY)])
async def test_a_card_freed_later_remembers_who_answered(sqlite_db, by, priority):
    qid = await _ask(expired=False)
    await _answer(qid, by)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        assert row.lease_holder  # the holder left without reading the answer
        row.lease_until = utc_naive_now() - timedelta(minutes=1)
        assert await requeue_after_answer(db, row, qid)
        assert row.priority == priority and row.auto_pickup == (by == "owner")


async def test_an_agent_does_not_lift_a_wait_for_the_owner(sqlite_db):
    await _answer(await _ask(waiting_decision_owner="owner", waiting_reason="выбор"), "claude-duet")
    row, = await _all(RoomTaskRow)
    assert row.status == "blocked" and row.waiting_decision_owner == "owner"


@pytest.mark.parametrize("by", ["pm", "claude-duet", "owner"])
async def test_the_hourly_report_does_not_turn_an_answer_into_consent(sqlite_db, by):
    from dashboard.office_hourly_service import build_report

    await _answer(await _ask(), by)
    now = utc_naive_now() + timedelta(seconds=1)
    rows, asked, events = [await _all(model) for model in (RoomTaskRow, Question, RoomTaskEventRow)]
    report = build_report(rows, {(R, T): await _attention(now)}, asked, events, now)
    assert report.cards and not [e for e in report.results if e.kind == "answered"]
    shown = " ".join(str(card.info) for card in report.cards)
    assert "ладелец ответил" not in shown and "согласи" not in shown


async def _attention(now=None):
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        return (await attention_map(db, [row], now or utc_naive_now()))[R, T]


async def test_the_card_says_who_has_the_question(sqlite_db, monkeypatch):
    qid = await _ask()
    monkeypatch.delenv("PM_ENGINE", raising=False)
    await _mark(qid, "pm")
    assert (await _attention()).state == "needs_owner"
    monkeypatch.setenv("PM_ENGINE", "on")
    seen = await _attention()
    assert seen.state == "waiting" and seen.question_with == "PM" and seen.label_ru.startswith("вопрос у PM")
    now = utc_naive_now()
    assert (await _attention(now + timedelta(minutes=4))).state == "needs_owner"
    await _mark(qid, "private", until=pm_engine.private_until(now))
    assert (await _attention(now + timedelta(minutes=9))).question_with == "Duet и Dot"
    assert (await _attention(now + timedelta(minutes=11))).state == "needs_owner"
    await _mark(qid, "owner")
    assert (await _attention()).state == "needs_owner"


async def test_one_question_with_the_owner_is_enough(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    await _mark(await _ask(), "pm")
    async with get_session() as db:
        db.add(Question(room=R, task_id=T, asked_by="claude", question="Ещё?", status="open", asked_at=utc_naive_now()))
        await db.flush()
        second = await db.scalar(select(Question.qid).order_by(Question.qid.desc()))
    await _mark(second, "owner")
    assert (await _attention()).state == "needs_owner"


@pytest.mark.parametrize("engine,signal,kind", [("on", None, "agent"), ("off", "question", "owner")])
async def test_the_board_shows_the_holder(sqlite_db, monkeypatch, engine, signal, kind):
    monkeypatch.setenv("PM_ENGINE", engine)
    await _mark(await _ask(), "pm")
    item, = (await board_view(utc_naive_now())).items
    assert item.owner_signal == signal and item.asks_owner == (engine == "off") and item.waits_for.kind == kind
    assert item.question_with == ("PM" if engine == "on" else None)


async def _old(qid, minutes):
    async with get_session() as db:
        (await db.get(Question, qid)).asked_at = utc_naive_now() - timedelta(minutes=minutes)


async def _mark(qid, state, **body):
    async with get_session() as db:
        await db.merge(Item(kind=pm_engine.MARK, id=str(qid), body={"state": state, **body}))


async def _sent(message_id=5):
    return await bot.send_next(AsyncMock(return_value=message_id), 7, 8)


@pytest.mark.parametrize("taken", [False, True])
async def test_with_off_only_a_question_the_engine_has_taken_waits(sqlite_db, monkeypatch, taken):
    monkeypatch.delenv("PM_ENGINE", raising=False)
    qid = await _ask()
    if taken:
        await _mark(qid, "pm")
        assert not await _sent()
        await _old(qid, 4)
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


async def test_with_on_the_owner_still_gets_one_reminder_after_a_day(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setattr(bot, "awake", lambda now: True)
    qid = await _ask(project="muai")
    await _mark(qid, "private", until=pm_engine.private_until(utc_naive_now()))
    await _old(qid, 25 * 60)
    assert not await _sent()  # Duet and DOT have it, the owner was not asked yet
    await _mark(qid, "owner")
    assert await _sent() and await _sent(6)
    assert not await _sent()


async def test_a_private_question_waits_ten_minutes_by_the_stored_deadline(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid, now = await _ask(), utc_naive_now()
    await _old(qid, 9)
    await _mark(qid, "private", until=pm_engine.private_until(now))
    assert pm_engine.private_until(now) == (now + timedelta(minutes=10)).isoformat(timespec="seconds")
    assert not await _sent()
    await _mark(qid, "private", until=(now - timedelta(seconds=1)).isoformat(timespec="seconds"))
    assert await _sent()
