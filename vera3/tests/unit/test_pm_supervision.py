"""The PM owns every non-terminal deadline except a real owner pause or question."""
from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from dashboard.watchdog_blocked import dispatch_blocked
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.room import questions, task_progress, tasks
from vera_shared.room.owner_actions import pause_by_owner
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
    assert await pm.reconcile_office(later) == ["missing"]
    assert not await pm._signal("main", "missing", later)
    assert not await pm.reconcile_office(later + timedelta(minutes=10))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "missing"))
        assert row.lease_holder == "claude" and row.fencing_token == 1 and row.status == "blocked"
        messages = list(await db.scalars(select(RoomMessageRow)))
        assert len(messages) == 2 and all(m.to_agent == "dot" for m in messages)
    await cancel_by_owner(room="main", task_id="missing", reason="no longer needed")
    assert not await pm.reconcile_office(later + timedelta(days=1))


async def test_owner_decisions_are_not_agent_timeouts(sqlite_db):
    for key in ("paused", "ask", "later", "agent", "review"):
        await _blocked(key)
    await pause_by_owner(room="main", task_id="paused", reason="owner decision")
    await snooze_by_owner(room="main", task_id="later", reason="owner delay", span=timedelta(hours=1))
    await questions.ask(room="main", task_id="ask", agent="claude", fencing_token=1, question="Which project?")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "agent"))
        row.waiting_decision_owner = "owner"  # no actual owner question or pause
        planning = await db.get(RoomTaskRow, ("main", "review"))
        planning.waiting_until = utc_naive_now() + timedelta(minutes=30)
    now = utc_naive_now() + timedelta(minutes=4)
    assert await pm.reconcile_office(now) == ["agent"]
    assert not await pm.reconcile_office(now)
    after = set(await pm.reconcile_office(now + timedelta(hours=2)))
    assert after == {"agent", "later", "review"}


async def test_unassigned_expired_and_failed_signal_retry(sqlite_db, monkeypatch):
    for key in ("expired", "returned"):
        await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=600)
    await tasks.release(room="main", task_id="returned", agent="claude", fencing_token=1, status="open")
    now = utc_naive_now() + timedelta(minutes=20)
    original = pm.add_message

    async def fail_one(*args, **kwargs):
        if kwargs["task_id"] == "expired":
            raise RuntimeError("simulated delivery failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(pm, "add_message", fail_one)
    assert await pm.reconcile_office(now) == ["returned"]
    monkeypatch.setattr(pm, "add_message", original)
    assert await pm.reconcile_office(now) == ["expired"]
    assert not await pm.reconcile_office(now)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "returned"))
        assert row.responsible == "PM_Astra_Acer" and row.next_checkpoint_at > now
        assert len(list(await db.scalars(select(RoomMessageRow)))) == 2
