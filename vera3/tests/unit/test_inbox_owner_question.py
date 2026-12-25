"""A question the owner alone can answer reaches Telegram. Any other open question reaches DOT and Duet."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from dashboard.console.inbox import jobs, owner_question, repo, stuck_signal
from dashboard.console.studio_team import state as st
from server_dispatcher.live import _route
from sqlalchemy import select
from test_inbox_one_triage import card, incoming, run, said
from test_server_dispatcher_core import T0, Clock, FakeQueue, item, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import alarm
from vera_shared.inbox.clarification import KIND
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
REAL = "Согласовать перенос экзамена на пятницу?"
SUMMARY = "Куратор просит перенести экзамен группы на пятницу."


async def ask(db, question=REAL, *, summary=SUMMARY, by="queue:agent.office@1/1", **over):
    await incoming(db, **{"source": "whatsapp", "action": False, **over})
    await st.put("inbox", "recovery", {"since": jobs.stamp(utc_naive_now() - timedelta(hours=1))})
    async with db() as s:
        event = await s.get(EventRow, 1)
        event.occurred_at, event.importance = utc_naive_now(), 10
    return await run(said(by=by, project="itstep", question=question, owner_context=summary))


async def signalled():
    key = await stuck_signal.check()
    if key is None:
        return None
    async with get_session() as db:
        return (await db.scalar(select(RoomTaskRow).where(RoomTaskRow.task_id == key))).next_action


async def test_a_question_of_the_model_reaches_telegram(sqlite_db):
    # The first triage saw nothing important. The dispatcher read the message and needs the owner.
    receipt = await ask(sqlite_db)
    assert receipt["review"] and await card() is None
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    text = send.await_args.args[1]
    assert REAL in text and SUMMARY in text and "#inbox:1" in text
    assert await signalled() is None


async def test_an_unsafe_summary_is_replaced(sqlite_db):
    await ask(sqlite_db, summary="Пишет boss@example.com, пароль 12345678")
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    text = send.await_args.args[1]
    assert owner_question.GENERAL in text and "пароль" not in text and "example" not in text


@pytest.mark.parametrize("over", [
    {"question": "Как поступить с этим сообщением?"}, {"question": "К какому проекту отнести переписку?"},
    {"question": "Кому передать эту заявку?"}, {"by": "rule:low_confidence"}, {"question": None},
    {"question": "Одобрить условия на example.com?"}])
async def test_a_question_of_the_route_goes_to_the_coordinators_once(sqlite_db, over):
    await ask(sqlite_db, **over)
    send = AsyncMock()
    assert not await office.send_next(send, 123, 456)
    assert (await st.find(KIND, "1"))["unasked"]
    step = await signalled()
    assert "№1" in step and "вопрос владельцу не отправлен" in step and "example" not in step
    mark = await st.find(*stuck_signal.KEY)
    await st.put(*stuck_signal.KEY, {**mark, "checked": "2020-01-01T00:00:00", "opened": "2020-01-01T00:00:00"})
    assert await signalled() is None
    send.assert_not_awaited()


async def test_a_question_that_became_too_old_is_not_left_silent(sqlite_db):
    await ask(sqlite_db)
    async with sqlite_db() as s:
        (await s.get(EventRow, 1)).occurred_at = utc_naive_now() - timedelta(days=2)
    assert not await office.send_next(AsyncMock(), 123, 456)
    row = await st.find(KIND, "1")
    assert row["delivery"] == "manual" and row["unasked"]
    assert "№1" in await signalled()


@pytest.mark.parametrize("change", ["answered", "card", "hidden"])
async def test_a_settled_question_is_not_signalled(sqlite_db, change):
    await ask(sqlite_db, question="Что делать с этим?")
    if change == "answered":
        await st.put(KIND, "1", {**await st.find(KIND, "1"), "status": "answered"})
    elif change == "card":
        await st.put(repo.RECEIPT, "1", {**await st.find(repo.RECEIPT, "1"), "task_id": "t"})
    else:
        async with sqlite_db() as s:
            (await s.get(EventRow, 1)).triage_status = "hidden"
    assert not await owner_question.find_unasked(utc_naive_now(), stuck_signal.SCAN)


async def test_a_threat_in_a_guessed_work_chat_is_an_alarm_not_a_question(sqlite_db):
    from server_dispatcher.decide import decide

    verdict = '{"reaction": "security_alert", "project": "itstep", "confidence": 0.9, "summary": "Вход в кабинет"}'
    result = _route(await decide(item(), ports(FakeQueue(ok_result(verdict)), Clock(T0)), idem_prefix="t"))
    assert result["route"] == "work" and not result["review"] and not result["question"]
    await incoming(sqlite_db)
    receipt = await run(result)
    assert not receipt.get("review") and not await st.find(KIND, "1") and await st.find(alarm.KIND, "1")
