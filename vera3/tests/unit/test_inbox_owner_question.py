"""An open question of the work contour stays in the Pult. DOT and Duet get its number, Telegram gets nothing."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from dashboard.console.inbox import owner_question, stuck_signal
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_one_triage import card, incoming, run, said
from test_server_dispatcher_core import T0, Clock, FakeQueue, item, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import alarm, jobs
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import KIND, telegram_allowed
from vera_shared.inbox.dispatch_core.decide_row import _route
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
REAL = "Согласовать перенос экзамена на пятницу?"


async def ask(db, question=REAL, project="itstep", **over):
    await incoming(db, **{"source": "whatsapp", "importance": 80, **over})
    await st.put("inbox", "recovery", {"since": jobs.stamp(utc_naive_now() - timedelta(hours=1))})
    async with db() as s:
        (await s.get(EventRow, 1)).occurred_at = utc_naive_now()
    return await run(said(project=project, question=question,
                          owner_context="Куратор просит перенести экзамен группы на пятницу."))


async def signalled():
    key = await stuck_signal.check()
    if key is None:
        return None
    async with get_session() as db:
        return (await db.scalar(select(RoomTaskRow).where(RoomTaskRow.task_id == key))).next_action


@pytest.mark.parametrize("project", ["itstep", "sinos"])
async def test_a_work_question_stays_in_the_pult_and_its_number_goes_to_the_coordinators_once(sqlite_db, project):
    receipt = await ask(sqlite_db, project=project)
    assert receipt["review"] and await card() is None
    send = AsyncMock()
    assert not await office.send_next(send, 123, 456)
    row = await st.find(KIND, "1")
    assert row["status"] == "open" and row["delivery"] == "manual" and row["unasked"]
    step = await signalled()
    assert "№1" in step and "вопрос не отправлен владельцу в Telegram" in step and "экзамен" not in step
    mark = await st.find(*stuck_signal.KEY)
    await st.put(*stuck_signal.KEY, {**mark, "checked": "2020-01-01T00:00:00", "opened": "2020-01-01T00:00:00"})
    assert await signalled() is None
    send.assert_not_awaited()


async def test_telegram_refuses_the_work_contour_even_for_an_old_queued_question(sqlite_db):
    await ask(sqlite_db)
    await st.put("inbox_job", "1", {"state": "decided"})
    async with get_session() as db:
        event, now = await db.get(EventRow, 1), utc_naive_now()
        assert await telegram_allowed(db, event, REAL, "personal", now)
        assert not await telegram_allowed(db, event, REAL, "itstep", now)
    row = await st.find(KIND, "1")
    await st.put(KIND, "1", {**{k: v for k, v in row.items() if k != "unasked"}, "delivery": "pending",
                             "owner_decision": True, "owner_context": "Куратор просит перенести экзамен."})
    assert not await office.send_next(AsyncMock(), 123, 456)
    assert (await st.find(KIND, "1"))["unasked"]


@pytest.mark.parametrize("change", ["answered", "card", "hidden"])
async def test_a_settled_question_is_not_signalled(sqlite_db, change):
    await ask(sqlite_db)
    if change == "answered":
        await st.put(KIND, "1", {**await st.find(KIND, "1"), "status": "answered"})
    elif change == "card":
        await st.put(repo.RECEIPT, "1", {**await st.find(repo.RECEIPT, "1"), "task_id": "t"})
    else:
        async with sqlite_db() as s:
            (await s.get(EventRow, 1)).triage_status = "hidden"
    assert not await owner_question.find_unasked(utc_naive_now(), stuck_signal.SCAN)


@pytest.mark.parametrize("leader,stage", [
    ({"status": "open", "delivery": "sent"}, None), ({"status": "open", "delivery": "pending"}, None),
    ({"status": "answered", "delivery": "sent"}, owner_question.STAGE), (None, owner_question.STAGE),
    ({"status": "open", "delivery": "manual", "unasked": True}, owner_question.STAGE),
    ({"status": "open", "delivery": "sending"}, owner_question.UNSURE),
    ({"status": "open", "delivery": "unknown"}, owner_question.UNSURE)])
async def test_a_grouped_question_is_not_lost_with_its_leader(sqlite_db, leader, stage):
    await incoming(sqlite_db)
    now = utc_naive_now()
    old = (now - timedelta(hours=1)).isoformat()
    if leader:
        await st.put(KIND, "9", {**leader, "at": old})
    question = {"status": "open", "delivery": "manual", "grouped_with": "9"}
    await st.put(KIND, "1", {**question, "at": now.isoformat()})
    assert not [f for f in await owner_question.find_unasked(now, stuck_signal.SCAN) if f["id"] == "1"]
    await st.put(KIND, "1", {**question, "at": old})
    found = {f["id"]: f["stage"] for f in await owner_question.find_unasked(now, stuck_signal.SCAN)}
    assert found.get("1") == stage


async def test_an_unconfirmed_message_of_telegram_is_signalled(sqlite_db):
    await incoming(sqlite_db)
    now = utc_naive_now()
    await st.put(KIND, "1", {"status": "open", "delivery": "unknown", "at": (now - timedelta(hours=1)).isoformat()})
    [found] = await owner_question.find_unasked(now, stuck_signal.SCAN)
    assert found["stage"] == owner_question.UNSURE and found["stage"] in stuck_signal.LABELS


@pytest.mark.parametrize("over,lost", [
    ({"delivery": "unknown", "repeat_at": 1}, False), ({"delivery": "unknown", "repeat_at": -5}, False),
    ({"delivery": "sending", "claimed_at": -2}, False), ({"delivery": "unknown", "repeat_at": -20}, True),
    ({"delivery": "unknown", "claimed_at": -20, "repeated": True}, True), ({"delivery": "sent"}, False)])
async def test_the_bot_first_checks_the_chat_and_repeats_itself(sqlite_db, over, lost):
    await incoming(sqlite_db)
    now = utc_naive_now()
    times = {key: (now + timedelta(minutes=value)).isoformat() if key.endswith("_at") else value
             for key, value in over.items()}
    question = {"status": "open", "delivery": "pending", "at": (now - timedelta(hours=1)).isoformat()}
    await st.put(KIND, "1", {**question, **times})
    found = await owner_question.find_unasked(now, stuck_signal.SCAN)
    assert [item["stage"] for item in found] == ([owner_question.UNSURE] if lost else [])


async def test_a_refusal_before_the_repeat_leaves_no_repeat_and_names_the_question(sqlite_db):
    """Both sides of `claim_incoming`: the repeat of an unclear message is dropped and somebody learns of it."""
    await ask(sqlite_db)
    past = (utc_naive_now() - timedelta(minutes=2)).isoformat()
    row = {k: v for k, v in (await st.find(KIND, "1")).items() if k != "unasked"}
    await st.put(KIND, "1", {**row, "delivery": "unknown", "repeat_at": past, "claimed_at": past, "digest": "x",
                             "owner_decision": True, "owner_context": "Куратор просит перенести экзамен."})
    send = AsyncMock()
    assert not await office.send_next(send, 123, 456)
    row = await st.find(KIND, "1")
    assert row["delivery"] == "manual" and row["unasked"] and "repeat_at" not in row
    send.assert_not_awaited()


async def test_a_threat_in_a_guessed_work_chat_is_an_alarm_not_a_question(sqlite_db):
    from vera_shared.inbox.dispatch_core.decide import decide

    verdict = '{"reaction": "security_alert", "project": "itstep", "confidence": 0.9, "summary": "Вход в кабинет"}'
    result = _route(await decide(item(), ports(FakeQueue(ok_result(verdict)), Clock(T0)), idem_prefix="t"))
    assert result["route"] == "work" and not result["review"] and not result["question"]
    await incoming(sqlite_db)
    receipt = await run(result)
    assert not receipt.get("review") and not await st.find(KIND, "1") and await st.find(alarm.KIND, "1")
