"""Ответ владельца возвращает ту же карточку в очередь: приоритет, паузы, аренда, повторы."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import (
    owner_actions,
    questions,
    recovery,
    task_progress,
    task_queue,
    tasks,
    watchdog,
)
from vera_shared.room.answer_requeue import ANSWERED_PRIORITY, PAUSE_PRIORITY
from vera_shared.room.owner_block import ANSWER_REQUEUE
from vera_shared.room.owner_task_actions import continue_by_owner, snooze_by_owner
from vera_shared.room.task_wait import wait
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, T = "main", "RQ"
PICK = {"room": R, "agent": "codex", "project": None, "lease_seconds": 60, "session": None,
        "account": None}


async def mutate(**fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        for k, v in fields.items():
            setattr(row, k, v)


async def row() -> RoomTaskRow:
    async with get_session() as s:
        found = await s.get(RoomTaskRow, (R, T))
        s.expunge(found)
        return found


async def events(kind: str) -> list[dict]:
    return [e for e in await task_progress.history(room=R, task_id=T, since_id=None, limit=200)
            if e["kind"] == kind]


async def asked(count: int = 1, *, live: bool = False, priority: int = 2,
                owner_wait: bool = False) -> list[int]:
    """Карточка с вопросами; без `live` аренда спросившего уже истекла."""
    tok = (await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600)
           )["fencing_token"]
    qids = [(await questions.ask(room=R, task_id=T, agent="claude", fencing_token=tok,
                                 question=f"q{n}?"))["qid"] for n in range(count)]
    if owner_wait:
        await wait(room=R, task_id=T, agent="claude", fencing_token=tok, until_seconds=3600,
                   reason="w", decision_owner="owner")
    await mutate(priority=priority)
    if not live:
        await mutate(lease_until=utc_naive_now() - timedelta(seconds=5))
    return qids


async def answer(qid: int, text: str = "a", **kw) -> bool:
    return (await questions.answer(room=R, task_id=T, qid=qid, text=text, **kw))[1]


@pytest.mark.parametrize(("before", "after"), [(0, 0), (1, 1), (2, ANSWERED_PRIORITY)])
async def test_answer_returns_the_same_card_with_priority(sqlite_db, before, after):
    [qid] = await asked(priority=before)
    assert await answer(qid)
    got = await row()
    assert (got.status, got.priority, got.owner, got.lease_holder) == ("open", after, None, None)
    [event] = await events("unblocked")
    assert event["data"] == {"requeue": ANSWER_REQUEUE, "qid": qid, "was": "blocked"}
    picked = await task_queue.next_task(**PICK)
    assert (picked["task_id"], picked["status"]) == (T, "in_progress")
    assert [q["qid"] for q in picked["answered_questions"]] == [qid]
    assert picked["answered_questions"][0]["answers"][0]["text"] == "a"
    assert (await events("claimed"))[-1]["data"] == {"via": "next", "answered_qids": [qid]}
    await questions.ack(room=R, task_id=T, qid=qid, agent="codex",
                        fencing_token=picked["fencing_token"])
    assert (await row()).status == "in_progress"
    async with get_session() as s:
        assert await s.scalar(select(func.count()).select_from(RoomTaskRow)) == 1


async def test_pause_priority_is_kept(sqlite_db):
    [qid] = await asked(priority=PAUSE_PRIORITY)
    assert await answer(qid)
    got = await row()
    assert (got.status, got.priority) == ("blocked", PAUSE_PRIORITY)
    assert not await events("unblocked")
    assert await task_queue.next_task(**PICK) is None


async def test_live_lease_keeps_the_holder_and_gets_priority(sqlite_db):
    [qid] = await asked(live=True)
    before = await row()
    assert await answer(qid)
    got = await row()
    assert got.priority == ANSWERED_PRIORITY
    assert (got.status, got.lease_holder, got.fencing_token, got.lease_until) == (
        "blocked", "claude", before.fencing_token, before.lease_until)
    assert not await events("unblocked")
    assert await task_queue.next_task(**PICK) is None


async def test_owner_pause_survives_until_the_owner_resumes(sqlite_db):
    [qid] = await asked()
    await owner_actions.pause_by_owner(room=R, task_id=T, reason="r")
    await answer(qid)
    assert (await row()).priority == ANSWERED_PRIORITY
    assert await task_queue.next_task(**PICK) is None
    with pytest.raises(tasks.TaskBusy, match="paused"):
        await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=60)
    await owner_actions.resume_by_owner(room=R, task_id=T, reason="r")
    assert (await task_queue.next_task(**PICK))["task_id"] == T


async def test_snooze_survives_an_answer(sqlite_db):
    [qid] = await asked()
    await snooze_by_owner(room=R, task_id=T, reason="r", span=timedelta(hours=2))
    await answer(qid)
    assert await task_queue.next_task(**PICK) is None
    await continue_by_owner(room=R, task_id=T, reason="r")
    assert (await task_queue.next_task(**PICK))["task_id"] == T


async def test_recovery_hold_survives_an_answer(sqlite_db):
    [qid] = await asked()
    await mutate(recovery_hold=True)
    await answer(qid)
    assert (await row()).recovery_hold is True
    assert await task_queue.next_task(**PICK) is None
    await recovery.start(room=R, task_id=T, expected_fencing_token=1)
    assert (await task_queue.next_task(**PICK))["task_id"] == T


async def test_owner_wait_for_this_question_is_cleared(sqlite_db):
    [qid] = await asked(owner_wait=True)
    await answer(qid)
    got = await row()
    assert (got.waiting_until, got.waiting_reason, got.waiting_decision_owner) == (None,) * 3
    [event] = await events("wait_resolved")
    assert event["data"] == {"by": "owner", "qid": qid}
    assert (await task_queue.next_task(**PICK))["task_id"] == T


async def test_unrelated_owner_wait_is_kept(sqlite_db):
    [qid] = await asked()
    await mutate(waiting_decision_owner="owner", waiting_reason="другое решение")
    await answer(qid)
    assert (await row()).waiting_decision_owner == "owner"
    assert not await events("wait_resolved")
    assert await task_queue.next_task(**PICK) is None


async def test_repeated_and_supplementary_answers_requeue_once(sqlite_db):
    [qid] = await asked()
    assert await answer(qid)
    assert not await answer(qid)
    assert await answer(qid, "b")
    assert len(await events("unblocked")) == 1
    picked = await task_queue.next_task(**PICK)
    assert [a["text"] for a in picked["answered_questions"][0]["answers"]] == ["a", "b"]
    assert await task_queue.next_task(**PICK) is None


async def test_card_returns_only_after_the_last_open_question(sqlite_db):
    first, second = await asked(2)
    await answer(first)
    got = await row()
    assert (got.status, got.priority) == ("blocked", 2)
    assert not await events("unblocked")
    await answer(second)
    assert len(await events("unblocked")) == 1
    picked = await task_queue.next_task(**PICK)
    assert [q["qid"] for q in picked["answered_questions"]] == [first, second]


async def test_new_question_closes_the_queue_again(sqlite_db):
    [qid] = await asked()
    await answer(qid)
    tok = (await task_queue.next_task(**PICK))["fencing_token"]
    again = (await questions.ask(room=R, task_id=T, agent="codex", fencing_token=tok,
                                 question="ещё?"))["qid"]
    await answer(again)  # аренда жива: событие возврата не пишется
    await mutate(status="open", lease_holder=None, lease_until=None)
    assert await task_queue.next_task(**PICK) is None


async def test_card_under_review_is_not_reopened(sqlite_db):
    [qid] = await asked(live=True)
    await task_progress.set_state(room=R, task_id=T, agent="claude", fencing_token=1,
                                  state="review", reason="r")
    await mutate(lease_until=utc_naive_now() - timedelta(seconds=5))
    await answer(qid)
    assert ((await row()).status, (await row()).priority) == ("blocked", ANSWERED_PRIORITY)
    assert not await events("unblocked")


async def test_answer_not_from_the_owner_changes_nothing(sqlite_db):
    [qid] = await asked()
    await answer(qid, by="svc-example")
    assert ((await row()).status, (await row()).priority) == ("blocked", 2)


@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_finished_card_is_untouched(sqlite_db, status):
    [qid] = await asked()
    await mutate(status=status)
    with pytest.raises(questions.QuestionState):
        await answer(qid)
    assert ((await row()).status, (await row()).priority) == (status, 2)
    assert not await events("unblocked")


async def pass_at(minutes: int) -> list[tuple]:
    return (await watchdog.run_once(utc_naive_now() + timedelta(minutes=minutes)))["actions"]


@pytest.mark.parametrize("project", ["Academy", "muai", None])
async def test_answer_whose_holder_vanished_returns_the_card(sqlite_db, project):
    [qid] = await asked(live=True)
    await mutate(project=project)
    await answer(qid)
    assert await pass_at(5) == []  # the holder may still read the answer
    assert (await row()).status == "blocked"
    await mutate(lease_until=utc_naive_now() - timedelta(seconds=5))
    assert await pass_at(0) == [(R, T, "unblocked")]
    got = await row()
    assert (got.status, got.lease_holder, got.priority, got.auto_pickup) == ("open", None, ANSWERED_PRIORITY, True)
    assert await pass_at(1) == []
    picked = await task_queue.next_task(**PICK)
    assert picked["answered_questions"][0]["answers"][0]["text"] == "a"


async def test_answer_left_on_a_released_card_returns_it(sqlite_db):
    [qid] = await asked(live=True)
    await answer(qid)
    await tasks.release(room=R, task_id=T, agent="claude", fencing_token=1, status="blocked")
    assert await pass_at(0) == [(R, T, "unblocked")]


async def test_vanished_holder_with_an_open_question_or_a_pause_waits_for_the_owner(sqlite_db):
    first, second = await asked(2, live=True)
    await answer(first)
    await mutate(lease_until=utc_naive_now() - timedelta(seconds=5))
    assert await pass_at(0) == []
    await answer(second)
    assert (await row()).status == "open"
    await mutate(status="blocked")
    await owner_actions.pause_by_owner(room=R, task_id=T, reason="r")
    assert await pass_at(0) == []
