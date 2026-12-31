"""The PM owns every non-terminal deadline including a periodic review of pending owner questions."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard import pm_supervision as pm
from dashboard.watchdog_blocked import dispatch_blocked
from office_pm_helpers import coordinator_on, listen
from question_kit import for_the_owner
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_routing import OfficeProjectGrantRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.room import questions, task_progress, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.owner_block import BY_OWNER, pause_state
from vera_shared.room.owner_task_actions import cancel_by_owner, snooze_by_owner
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _blocked(key):
    await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=3600)
    await task_progress.set_state(room="main", task_id=key, agent="claude", fencing_token=1,
                                  state="blocked", reason="missing access")


async def test_blocked_dispatch_is_not_completion(sqlite_db):
    await _blocked("missing")
    now = utc_naive_now() + timedelta(minutes=3)
    assert await dispatch_blocked(now) == ["missing"]
    assert not await pm.reconcile_office(now)
    later = now + timedelta(minutes=16)
    assert not await pm.reconcile_office(later)  # the holder was asked already
    assert not await pm._signal("main", "missing", later)
    assert not await pm.reconcile_office(later + timedelta(minutes=10))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "missing"))
        assert row.lease_holder == "claude" and row.fencing_token == 1 and row.status == "blocked"
        messages = list(await db.scalars(select(RoomMessageRow)))
        assert [m.to_agent for m in messages] == ["claude"]
    await cancel_by_owner(room="main", task_id="missing", reason="no longer needed")
    assert not await pm.reconcile_office(later + timedelta(days=1))


async def test_owner_decisions_are_not_agent_timeouts(sqlite_db):
    for key in ("paused", "ask", "later", "agent", "review"):
        await _blocked(key)
    await pause_by_owner(room="main", task_id="paused", reason="owner decision")
    await snooze_by_owner(room="main", task_id="later", reason="owner delay", span=timedelta(hours=1))
    await questions.ask(room="main", task_id="ask", agent="claude", fencing_token=1, question="Which project?")
    await for_the_owner()
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "agent"))
        row.waiting_decision_owner = "owner"  # no actual owner question or pause
        planning = await db.get(RoomTaskRow, ("main", "review"))
        planning.waiting_until = utc_naive_now() + timedelta(minutes=30)
        paused = await db.get(RoomTaskRow, ("main", "paused"))
        paused.auto_pickup = False
        before_pause = (paused.status, paused.lease_holder, paused.lease_until,
                        paused.fencing_token, paused.auto_pickup)
    now = utc_naive_now() + timedelta(minutes=4)
    assert await pm.reconcile_office(now) == ["agent"]
    assert not await pm.reconcile_office(now)
    after = set(await pm.reconcile_office(now + timedelta(hours=2)))
    # A finite wait can expire; an explicit owner pause still requires an owner decision.
    assert after == {"later", "review"}
    async with get_session() as db:
        for key in ("agent", "ask"):
            row = await db.get(RoomTaskRow, ("main", key))
            assert row.status == "open" and not row.lease_holder and not row.waiting_decision_owner
        paused = await db.get(RoomTaskRow, ("main", "paused"))
        assert (paused.status, paused.lease_holder, paused.lease_until,
                paused.fencing_token, paused.auto_pickup) == before_pause
        assert (await pause_state(db, "main", "paused"))[BY_OWNER]
        assert not list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == "paused",
            RoomTaskEventRow.kind.in_(("resumed", "watchdog_action", "lease_expired", "handoff_offer")),
        )))
        assert not list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == "paused")))


async def test_unassigned_expired_and_failed_signal_retry(sqlite_db, monkeypatch):
    for key in ("expired", "returned"):
        await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=600)
    await tasks.release(room="main", task_id="returned", agent="claude", fencing_token=1, status="open")
    now = utc_naive_now() + timedelta(minutes=20)
    original = pm.record_event

    async def fail_one(*args, **kwargs):
        if kwargs["task_id"] == "expired":
            raise RuntimeError("simulated delivery failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(pm, "record_event", fail_one)
    assert await pm.reconcile_office(now) == ["returned"]
    monkeypatch.setattr(pm, "record_event", original)
    assert await pm.reconcile_office(now) == ["expired"]
    assert not await pm.reconcile_office(now)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "returned"))
        assert row.responsible == "PM" and row.next_checkpoint_at > now
        assert not list(await db.scalars(select(RoomMessageRow)))


async def test_owner_review_is_recorded_once_without_reassigning_or_disclosing(sqlite_db):
    await tasks.claim(room="main", task_id="choice", agent="claude", lease_seconds=3600)
    await questions.ask(room="main", task_id="choice", agent="claude", fencing_token=1,
                        question="private detail")
    await for_the_owner()
    now = utc_naive_now()
    assert not await pm.reconcile_office(now + timedelta(minutes=59))
    due = now + timedelta(hours=1, seconds=1)
    assert await pm.reconcile_office(due) == ["choice"]
    assert not await pm.reconcile_office(due + timedelta(minutes=30))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "choice"))
        assert (row.status, row.lease_holder, row.fencing_token) == ("blocked", "claude", 1)
        assert not list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.from_agent == "watchdog")))
        event = (await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.agent == "watchdog"))).one()
        assert "ждёт владельца" in event.text and "private detail" not in event.text
    assert (await questions.questions_of("main", "choice"))[0]["status"] == "open"
    # Nobody answered within the wait: the question stays open and the card is back in the queue.
    await coordinator_on(sqlite_db, due + timedelta(hours=6))
    await pm.reconcile_office(due + timedelta(hours=6))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "choice"))
        assert (row.status, row.lease_holder) == ("open", None)
        assert not any("private detail" in (e.text or "") for e in await db.scalars(
            select(RoomTaskEventRow).where(RoomTaskEventRow.agent == "watchdog")))
    assert (await questions.questions_of("main", "choice"))[0]["status"] == "open"


async def test_wait_and_snooze_rechecked_under_lock(sqlite_db):
    await _blocked("wait")
    now = utc_naive_now()
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "wait"))
        row.waiting_decision_owner = "owner"
        row.waiting_reason = "private reason"
        row.waiting_until = now + timedelta(hours=2)
    assert not await pm.reconcile_office(now + timedelta(minutes=90))
    await snooze_by_owner(room="main", task_id="wait", reason="later", span=timedelta(hours=4))
    assert not await pm._signal("main", "wait", now + timedelta(hours=3))
    async with get_session() as db:  # the owner's deferral still holds the wait that ran out an hour ago
        row = await db.get(RoomTaskRow, ("main", "wait"))
        assert (row.status, row.waiting_reason, row.waiting_decision_owner) == ("blocked", "private reason", "owner")
    await pm.reconcile_office(now + timedelta(hours=5))
    async with get_session() as db:  # both ran out: the card is in the queue, nobody decided for the owner
        row = await db.get(RoomTaskRow, ("main", "wait"))
        assert (row.status, row.waiting_reason, row.waiting_decision_owner) == ("open", None, None)


async def test_answer_supersedes_scheduled_review(sqlite_db):
    await tasks.claim(room="main", task_id="choice", agent="claude", lease_seconds=3600)
    await questions.ask(room="main", task_id="choice", agent="claude", fencing_token=1, question="project?")
    q = (await questions.questions_of("main", "choice"))[0]
    await questions.answer(room="main", task_id="choice", qid=q["qid"], text="Vera")
    assert await pm.reconcile_office(utc_naive_now() + timedelta(minutes=4)) == ["choice"]
    async with get_session() as db:
        msg = await db.scalar(select(RoomMessageRow).where(RoomMessageRow.from_agent == "watchdog"))
        assert msg.status == "request" and msg.to_agent == "claude"
        assert "Подтверди ответ" in msg.body


async def test_released_answer_is_addressed_to_a_free_granted_replacement(sqlite_db):
    key, name = "returned-answer", "VeraReplacement"
    await tasks.open_task(room="main", task_id=key, agent="claude", title="Проверка", paths=None,
                          project="Vera", auto_pickup=True)
    first = await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=600)
    q = await questions.ask(room="main", task_id=key, agent="claude",
                            fencing_token=first["fencing_token"], question="Что выбрать?")
    await tasks.release(room="main", task_id=key, agent="claude",
                        fencing_token=first["fencing_token"], status="blocked")
    await questions.answer(room="main", task_id=key, qid=q["qid"], text="Сохранённый ответ")
    instance = await register_instance(principal="dot", label=name, session=name,
                                      client_info={"executor_model": "gpt-6.2-sol"})
    await add(sqlite_db, here(name), OfficeProjectGrantRow(
        room="main", project="muai", principals=["dot"], version=1,
        changed_by="owner", reason="synthetic"))
    later = utc_naive_now() + timedelta(minutes=3)
    await listen(sqlite_db, name, later - timedelta(seconds=30))
    assert await pm.reconcile_office(later) == [key]
    async with get_session() as db:
        msg = await db.scalar(select(RoomMessageRow).where(RoomMessageRow.from_agent == "watchdog"))
        row = await db.get(RoomTaskRow, ("main", key))
        assert msg.to_agent == "dot" and msg.body.startswith(name) and "Сохранённый ответ" not in msg.body
        assert row.lease_holder is None and row.status == "open"
    lease = await tasks.claim(room="main", task_id=key, agent="dot", lease_seconds=600,
                              instance=instance["instance"], session=name)
    assert lease["answered_questions"][0]["qid"] == q["qid"]
    await questions.ack(room="main", task_id=key, qid=q["qid"], agent="dot",
                        fencing_token=lease["fencing_token"], instance=instance["instance"])
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", key))).status == "in_progress"


@pytest.mark.parametrize("asked", ["First", "Second"])
async def test_answered_card_stays_with_the_session_already_asked(sqlite_db, monkeypatch, asked):
    async def routes(db, now, project, goal, **kwargs):
        return {name: SimpleNamespace(principal="dot", instance_id=None) for name in ("First", "Second")}

    monkeypatch.setattr(pm.selection, "pm_routes", routes)
    await tasks.open_task(room="main", task_id="answered", agent="claude", title="Проверка", paths=None,
                          project="Vera", auto_pickup=True)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "answered"))
        row.responsible = asked
        assert (await pm._answer_recipient(db, row, utc_naive_now()))[0] == asked


async def test_partial_answer_triggers_single_early_review(sqlite_db):
    await tasks.claim(room="main", task_id="pair", agent="claude", lease_seconds=3600)
    for question in ("first?", "second?"):
        await questions.ask(room="main", task_id="pair", agent="claude", fencing_token=1, question=question)
    await for_the_owner()
    first, second = await questions.questions_of("main", "pair")
    await questions.answer(room="main", task_id="pair", qid=first["qid"], text="Vera")
    now = utc_naive_now() + timedelta(minutes=3)
    assert await pm.reconcile_office(now) == ["pair"]
    assert not await pm.reconcile_office(now + timedelta(minutes=1))
    async with get_session() as db:
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.agent == "watchdog"))
        assert f"№{second['qid']}" in event.text
        assert f"№{first['qid']}" not in event.text
