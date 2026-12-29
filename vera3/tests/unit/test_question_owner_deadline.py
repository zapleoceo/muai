"""Duet and DOT are both silent, for example their laptops are off: the owner gets the question and unlocks the card."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office import pm_engine, question_handoff
from vera_shared.room import messages, owner_actions, questions, tasks
from vera_shared.room.office_report import task_link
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
    for text in send.await_args.args:  # the number and the link, the text stays in the dashboard
        assert "Какой формат" not in text and "Исходное" not in text and task_link(T, R) in text

    chat = NS(id=OWNER, type="private")
    sent = NS(chat=chat, message_id=101, from_user=NS(id=BOT), text=send.await_args.args[1])
    reply = NS(chat=chat, from_user=NS(id=OWNER), reply_to_message=sent, message_id=501, text="ДД.ММ", reply=AsyncMock())
    assert await bot.handle_reply(reply, OWNER, BOT)
    assert (await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=600))["status"] == "in_progress"


@pytest.mark.parametrize("fields", [{"personal": True}, {"personal": None, "project": "Семья"}, {"personal": None, "project": "СЕМЬЯ"}])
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


async def test_a_repeat_made_by_the_old_code_still_gets_its_full_window(sqlite_db, monkeypatch):
    """The old code left the expired `until` in the mark when it made the repeat."""
    monkeypatch.setenv("PM_ENGINE", "off")
    qid = await _ask()
    send, start = AsyncMock(return_value=101), utc_naive_now().replace(microsecond=0)
    async with get_session() as db:
        db.add(Item(kind=pm_engine.MARK, id=str(qid), body={
            "id": str(qid), "state": pm_engine.WITH_PRIVATE, "task_id": T, "at": (start - WINDOW).isoformat(),
            "until": (start - timedelta(minutes=1)).isoformat(), pm_engine.REPEATED: start.isoformat()}))
    assert not await _pass(monkeypatch, send, start)
    assert not await _pass(monkeypatch, send, start + WINDOW - timedelta(seconds=1))
    assert await _pass(monkeypatch, send, start + WINDOW)
    send.assert_awaited_once()


async def test_an_old_question_is_reminded_a_day_after_it_reached_the_owner(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid, send, start = await _ask(project="muai"), AsyncMock(side_effect=[101, 102]), utc_naive_now()
    async with get_session() as db:
        (await db.get(RoomTaskQuestionRow, qid)).asked_at = start - timedelta(days=3)
    for passed in range(2):
        assert not await _pass(monkeypatch, send, start + passed * WINDOW)
    sent = start + 2 * WINDOW
    assert await _pass(monkeypatch, send, sent)
    assert not await _pass(monkeypatch, send, sent + bot.REMIND_AFTER - timedelta(minutes=1))
    assert await _pass(monkeypatch, send, sent + bot.REMIND_AFTER)
    assert "Напоминание" in send.await_args.args[1] and "Какой формат" not in send.await_args.args[1]


async def test_a_card_paused_by_the_owner_waits_until_he_resumes_it(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    await _ask()
    send, start = AsyncMock(return_value=101), utc_naive_now()
    for passed in range(2):
        assert not await _pass(monkeypatch, send, start + passed * WINDOW)
    await owner_actions._set_owner_pause(R, T, "Пауза", paused=True, actor="owner")
    assert not await _pass(monkeypatch, send, start + 3 * WINDOW)
    await owner_actions._set_owner_pause(R, T, "Дальше", paused=False, actor="owner")
    assert await _pass(monkeypatch, send, start + 3 * WINDOW)


async def _to_the_owner(monkeypatch: pytest.MonkeyPatch, send: AsyncMock, start: datetime) -> datetime:
    """Both requests are over. Returns the moment when the question is for the owner."""
    for passed in range(2):
        assert not await _pass(monkeypatch, send, start + passed * WINDOW)
    return start + 2 * WINDOW


async def _handed_over(monkeypatch: pytest.MonkeyPatch, step: str) -> tuple[AsyncMock, datetime]:
    """The question is for the owner already, and `step` is the next message to him."""
    send = AsyncMock(side_effect=[ConnectionRefusedError(), 102] if step == "retry" else [101, 102])
    at = await _to_the_owner(monkeypatch, send, utc_naive_now())
    if step == "claim":
        assert await question_handoff.route_next(at, set())  # the change comes between the two transactions
        return send, at
    assert await _pass(monkeypatch, send, at)
    return send, at + (bot.REMIND_AFTER if step == "reminder" else timedelta(hours=1))


STEPS = pytest.mark.parametrize("step", ["claim", "retry", "reminder"])


@STEPS
async def test_a_pause_after_the_handover_stops_every_message(sqlite_db, monkeypatch, step):
    monkeypatch.setenv("PM_ENGINE", "off")
    await _ask(project="muai")
    send, at = await _handed_over(monkeypatch, step)
    before = send.await_count
    await owner_actions._set_owner_pause(R, T, "Пауза", paused=True, actor="owner")
    assert not await _pass(monkeypatch, send, at) and send.await_count == before
    await owner_actions._set_owner_pause(R, T, "Дальше", paused=False, actor="owner")
    assert await _pass(monkeypatch, send, at) and send.await_count == before + 1


@STEPS
async def test_a_card_made_personal_after_the_handover_sends_nothing(sqlite_db, monkeypatch, step):
    monkeypatch.setenv("PM_ENGINE", "off")
    await _ask(project="muai")
    send, at = await _handed_over(monkeypatch, step)
    before = send.await_count
    async with get_session() as db:
        (await db.get(RoomTaskRow, (R, T))).personal = True
    for later in (timedelta(0), WINDOW, timedelta(days=2)):
        assert not await _pass(monkeypatch, send, at + later)
    assert send.await_count == before


@STEPS
async def test_a_reply_of_a_curator_after_the_handover_holds_the_message(sqlite_db, monkeypatch, step):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid = await _ask(project="muai")
    send, at = await _handed_over(monkeypatch, step)
    before = send.await_count
    posted, _ = await messages.post_message(
        room=R, message_id="busy", from_agent="claude-duet", task_id=T, status="ack", body="Разбираюсь",
        in_reply_to=pm_engine.request_id(qid, "claude-duet", repeat=True))
    async with get_session() as db:
        (await db.get(RoomMessageRow, posted["id"])).created_at = at
    assert not await _pass(monkeypatch, send, at) and send.await_count == before
    assert await _pass(monkeypatch, send, at + WINDOW) and send.await_count == before + 1


@pytest.mark.parametrize("agent,session,to_question,waits", [
    ("claude-duet", None, False, True), ("dot", "DOT", False, True), ("dot", "dev", False, False),
    ("dot", "DOT", True, False)])  # a reply to the question itself carries the session name that its sender wrote
async def test_a_fresh_reply_of_a_curator_gives_one_more_window(sqlite_db, monkeypatch, agent, session, to_question, waits):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid, send = await _ask(), AsyncMock(return_value=101)
    at = await _to_the_owner(monkeypatch, send, utc_naive_now())
    reply_to = questions.question_message_id(qid) if to_question else pm_engine.request_id(qid, agent, repeat=True)
    posted, _ = await messages.post_message(room=R, message_id="busy", from_agent=agent, from_session=session, task_id=T,
                                            status="ack", body="Разбираюсь", in_reply_to=reply_to)
    async with get_session() as db:
        (await db.get(RoomMessageRow, posted["id"])).created_at = at - timedelta(minutes=1)
    assert await _pass(monkeypatch, send, at) != waits
    if waits:
        assert await _pass(monkeypatch, send, at + WINDOW)
    send.assert_awaited_once()


async def test_a_confirmed_need_keeps_the_text_and_the_reason(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid, send = await _ask(), AsyncMock(return_value=101)
    at = await _to_the_owner(monkeypatch, send, utc_naive_now())
    assert await question_handoff.route_next(at, set())
    await messages.post_message(room=R, message_id="need", from_agent="claude-duet", task_id=T, status=pm_engine.CONFIRMS,
                                body="Решает только Дима", in_reply_to=pm_engine.request_id(qid, "claude-duet"))
    assert await _pass(monkeypatch, send, at)
    assert "Какой формат даты?" in send.await_args.args[1] and "Решает только Дима" in send.await_args.args[1]
