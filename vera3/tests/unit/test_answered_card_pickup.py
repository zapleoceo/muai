"""An owner's answer puts the card back into automatic pickup, and every other hold stays in force."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import delivery_recovery, jobs
from dashboard.console.studio_team import state as st
from test_inbox_delivery_recovery import event, task
from test_inbox_dispatch import add
from test_inbox_recovery import configure
from test_open_pool import _join
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.offers_repo import can_receive_offer
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import owner_task_actions, questions, task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.visit import visit_work
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = {"room": "main", "task_id": "asked"}
PICK = {"room": "main", "agent": "claude", "project": None, "lease_seconds": 600, "session": None, "account": None}


async def _asked(db, *, replied=True, questions_count=1):
    """The author asked, released the card, and the owner replied afterwards."""
    row = task("asked")
    row.project, row.responsible = "Vera", SERVER_DISPATCHER
    await add(db, row, event("asked", "created", id=71))
    token = (await tasks.claim(**KEY, agent="codex", lease_seconds=600))["fencing_token"]
    qids = [(await questions.ask(**KEY, agent="codex", fencing_token=token, question=f"Вопрос {n}?"))["qid"]
            for n in range(questions_count)]
    await tasks.release(**KEY, agent="codex", fencing_token=token, status="blocked")
    if replied:
        await questions.answer(**KEY, qid=qids[0], text="Да, делай")
    return qids


async def _change(db, **values):
    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", "asked"))
        for key, value in values.items():
            setattr(row, key, value)


async def _next():
    return await task_queue.next_task(**PICK, resume_answered=True)


async def test_next_hands_out_an_answered_card_with_the_answer(sqlite_db):
    [qid] = await _asked(sqlite_db)
    handle = (await register_instance(principal="claude"))["instance"]
    result = await visit_work(room="main", agent="claude", instance=handle, project=None, session=None,
                              account=None, lease_seconds=600)
    card = result["task"]
    assert result["action"] == "claimed" and card["task_id"] == "asked" and card["fencing_token"] == 2
    [reply] = card["answered_questions"]
    assert reply["qid"] == qid and reply["answers"][0]["text"] == "Да, делай"
    # The executor still confirms the answer. Only that ends the block.
    assert card["status"] == "blocked"
    await questions.ack(**KEY, qid=qid, agent="claude", fencing_token=2, instance=handle)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "asked"))).status == "in_progress"


async def test_worker_that_cannot_confirm_an_answer_is_not_given_the_card(sqlite_db):
    await _asked(sqlite_db)
    assert await task_queue.next_task(**PICK) is None
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "asked"))
        assert not await can_receive_offer(db, row, utc_naive_now(), "broker-claude")


async def test_open_question_keeps_the_card(sqlite_db):
    await _asked(sqlite_db, replied=False)
    assert await _next() is None


async def test_one_answer_of_two_is_not_enough(sqlite_db):
    qids = await _asked(sqlite_db, questions_count=2)
    assert await _next() is None
    await questions.answer(**KEY, qid=qids[1], text="И это тоже")
    assert (await _next())["task_id"] == "asked"


HOLDS = [{"auto_pickup": False}, {"recovery_hold": True}, {"depends_on": ["missing"]},
         {"pending_handoff_to": "dot"}, {"waiting_decision_owner": "owner"}, {"waiting_reason": "Ждём поставщика"},
         {"waiting_reason": "CI", "waiting_until": "later"}]


async def _hold(db, change):
    await _change(db, **{key: utc_naive_now() + timedelta(hours=1) if value == "later" else value
                         for key, value in change.items()})


@pytest.mark.parametrize("change", HOLDS)
async def test_other_holds_stay_in_force(sqlite_db, change):
    await configure()
    await _asked(sqlite_db)
    await _hold(sqlite_db, change)
    assert await _next() is None
    await delivery_recovery.recover_deliveries()
    assert not await st.find(jobs.DELIVERY, "71")


async def test_owner_deferral_and_pause_stay_in_force(sqlite_db):
    await configure()
    await _asked(sqlite_db)
    await owner_task_actions.snooze_by_owner(**KEY, reason="later")
    assert await _next() is None
    await owner_task_actions.continue_by_owner(**KEY, reason="continue")
    await add(sqlite_db, event("asked", "paused", agent="owner", data={"by": "owner"}))
    assert await _next() is None
    await delivery_recovery.recover_deliveries()
    assert not await st.find(jobs.DELIVERY, "71")


async def test_card_blocked_again_after_the_answer_is_left_alone(sqlite_db):
    """Whoever read the answer and still returned a blocked card waits for something else."""
    await configure()
    await _asked(sqlite_db)
    token = (await tasks.claim(**KEY, agent="dot", lease_seconds=600))["fencing_token"]
    await tasks.release(**KEY, agent="dot", fencing_token=token, status="blocked", note="Ждём поставщика")
    assert await _next() is None
    await delivery_recovery.recover_deliveries()
    assert not await st.find(jobs.DELIVERY, "71")


async def test_dispatcher_sends_the_answered_card_to_a_listening_session(sqlite_db):
    await configure()
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _asked(sqlite_db)
    await delivery_recovery.recover_deliveries()
    assert (await st.find(jobs.DELIVERY, "71"))["state"] == "queued"
    from dashboard.console.inbox import delivery, selection

    async with sqlite_db() as db:
        item = await db.get(Item, (jobs.DELIVERY, "71"))
        row = await db.get(RoomTaskRow, ("main", "asked"))
        await delivery._advance(db, item, row, utc_naive_now(), server_dispatcher=True)
        assert (item.body["state"], row.responsible, row.status) == ("sent", "Fresh", "blocked")
        await db.flush()
        assert (await selection.reserved_slots(db, "main", utc_naive_now()))["fresh"] == 1
    taken = await task_queue.next_task(**{**PICK, "session": "Fresh"}, instance=joined["instance"],
                                       resume_answered=True)
    assert taken["task_id"] == "asked" and taken["answered_questions"]
    async with sqlite_db() as db:
        item = await db.get(Item, (jobs.DELIVERY, "71"))
        row = await db.get(RoomTaskRow, ("main", "asked"))
        await delivery._advance(db, item, row, utc_naive_now(), server_dispatcher=True)
        assert item.body["state"] == "accepted"
