"""An input without a project is judged by its content, and old unresolved ones get one more pass."""
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import handover, jobs, rapid, repo, second_pass
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from server_dispatcher.decide import decide
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from test_server_dispatcher_core import T0, Clock, FakeQueue, item, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import alarm
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture
def one(monkeypatch):
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    monkeypatch.setenv("INBOX_STORE", "kv")


async def judge(**verdict):
    answer = ok_result(json.dumps({"confidence": 0.9, **verdict}))
    decision = await decide(item(), ports(FakeQueue(answer), Clock(T0)), idem_prefix="t", live=True,
                            project="personal", unplaced=True)
    return live._route_unplaced(decision)


@pytest.mark.parametrize("verdict,route,review", [
    ({"reaction": "no_action", "project": "veranda"}, "memory", False),
    ({"reaction": "spam"}, "noise", False),
    ({"reaction": "to_finance"}, "finance", False),
    ({"reaction": "assign", "needs_executor": True, "task": {"title": "Починить", "type": "ops"}}, "memory", True),
    ({"reaction": "needs_owner", "question": "Согласовать дату?"}, "memory", True),
])
async def test_unknown_project_is_still_judged(sqlite_db, verdict, route, review):
    result = await judge(**verdict)
    assert (result["route"], result["review"]) == (route, review)
    assert "project" not in result and "policy" not in result


async def test_it_step_work_keeps_its_project(sqlite_db):
    result = await judge(reaction="assign", project="itstep", needs_executor=True,
                         task={"title": "Проверить", "type": "ops"})
    assert result["project"] == "itstep" and result["review"]


async def stuck(db, ident=1, answer="Разберись сам", **over):
    await add(db, event(ident, project="zzz", received_at=utc_naive_now() - timedelta(hours=3)))
    await st.put(QUESTION, str(ident), {"event_id": ident, "room": office_room(), "status": "answered",
                                        "answer": answer})
    await st.put(jobs.INPUT, str(ident), {"state": "decided", "answer_attempts": 3})
    await st.put(repo.RECEIPT, str(ident), {
        "decision": "memory", "review": True, "answer_unresolved": True, "clarification": True,
        "dispatcher_reaction": "needs_owner", "task_id": None, "at": "2020-01-01T00:00:00", **over})


async def pass_over(ident, result):
    # SQLite has no reservation query, so the queued job is leased by hand.
    ticket = {**await st.find(jobs.INPUT, str(ident)), "fence": "f"}
    await st.put(jobs.INPUT, str(ident), ticket)
    agent = AsyncMock(return_value=result)
    await rapid.process_event(ticket, agent=agent)
    agent.assert_awaited_once()
    return await st.find(repo.RECEIPT, str(ident))


def said(reaction, route="memory", review=False):
    return {"route": route, "review": review, "save": True, "_dispatcher": {
        "item_id": 1, "by": "queue:agent.office@1/1", "confidence": 0.9, "reaction": reaction,
        "attempts": [], "served_model": None}}


async def test_old_row_is_closed_once_when_nothing_is_needed(sqlite_db, one):
    await configure()
    await stuck(sqlite_db)
    assert await second_pass.requeue_old() == 0
    job = await st.find(jobs.INPUT, "1")
    assert job["second_pass"] and job["due"] and job["clarification"]
    receipt = await pass_over(1, said("no_action"))
    assert (receipt["decision"], receipt["dispatcher_reaction"]) == ("memory", "no_action")
    assert not receipt.get("answer_unresolved") and not receipt.get("review") and receipt["reason"]
    await st.put(repo.RECEIPT, "1", {**receipt, "answer_unresolved": True, "at": "2020-01-01T00:00:00"})
    await second_pass.requeue_old()
    assert not (await st.find(jobs.INPUT, "1")).get("due")


async def test_old_row_with_work_goes_to_dot_and_duet(sqlite_db, one):
    await configure()
    await stuck(sqlite_db)
    await second_pass.requeue_old()
    receipt = await pass_over(1, said("security_alert", review=True))
    assert receipt["task_id"] == "vera-inbox-1" and receipt["handover"] == handover.ALARM
    assert not await st.find(alarm.KIND, "1")
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), "vera-inbox-1"))
    assert "Владелец уже ответил" in card.next_action and "Разберись сам" not in card.next_action


async def test_no_department_is_counted_for_an_answered_input(sqlite_db, one):
    await configure()
    await stuck(sqlite_db)
    await second_pass.requeue_old()
    receipt = await pass_over(1, said("assign", review=True))
    assert receipt["department"] == handover.NOTE and receipt["task_id"]


async def test_pass_is_small_and_yields_to_live_traffic(sqlite_db, one):
    await configure()
    for ident in range(1, 7):
        await stuck(sqlite_db, ident)
    await st.put(jobs.INPUT, "99", {"state": "queued", "due": "2020-01-01"})
    assert await second_pass.requeue_old() == 0
    assert not (await st.find(jobs.INPUT, "1")).get("due")
    async with get_session() as db:
        await db.delete(await db.get(Item, (jobs.INPUT, "99")))
    assert await second_pass.requeue_old() == second_pass.PAGE
    assert not (await st.find(jobs.INPUT, "5")).get("due")


@pytest.mark.parametrize("over", [
    {"task_id": "card"}, {"tx_id": 4}, {"at": "2999-01-01"}, {"answer_unresolved": False},
])
async def test_rows_with_a_result_are_left_alone(sqlite_db, one, over):
    await configure()
    await stuck(sqlite_db, **over)
    await second_pass.requeue_old()
    assert not (await st.find(jobs.INPUT, "1")).get("due")


async def test_waiting_reply_is_read_again_only_on_the_new_path(sqlite_db, one, monkeypatch):
    await configure()
    await stuck(sqlite_db, answer_unresolved=False, review=False, dispatcher_reaction="reply_needed")
    monkeypatch.setenv("INBOX_TRIAGE", "legacy")
    await second_pass.requeue_old()
    assert not (await st.find(jobs.INPUT, "1")).get("due")
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    await second_pass.requeue_old()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "pending"


async def test_the_model_reads_an_input_without_a_project(sqlite_db, one):
    await configure()
    await add(sqlite_db, event(1, project="zzz", received_at=utc_naive_now()))
    agent = AsyncMock(return_value=said("to_finance", route="finance"))
    await rapid.process_event(await lease(1), agent=agent)
    assert agent.await_args.args[0]["_unplaced"]
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["dispatcher_reaction"] == "to_finance" and not await st.find(QUESTION, "1")
