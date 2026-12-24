"""Blocked personal cards go to the Acer dispatcher, without waking the owner."""
from datetime import timedelta

import pytest
from dashboard import watchdog_blocked as wd
from legacy_cards import legacy_jira_cards
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.room import task_progress, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _state(key, state):
    await task_progress.set_state(room="main", task_id=key, agent="claude", fencing_token=1,
                                  state=state, reason="test")


async def _block(key):
    await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=3600)
    await _state(key, "blocked")


async def test_one_signal_per_block(sqlite_db):
    await _block("b")
    now = utc_naive_now()
    late = now + timedelta(seconds=61)
    assert not await wd.dispatch_blocked(now + timedelta(seconds=55))
    assert await wd.dispatch_blocked(late) == ["b"]
    assert not await wd._send("main", "b", late)  # second worker after acquiring the same lock
    await _state("b", "blocked")
    assert not await wd.dispatch_blocked(late)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "b"))
        assert row.responsible == "Acer_Dispatcher"
        assert row.next_checkpoint_at == late + timedelta(minutes=15)
        assert row.status == "blocked" and row.fencing_token == 1 and row.lease_holder == "claude"
        msg = (await db.scalars(select(RoomMessageRow))).one()
        assert (msg.to_agent, msg.status, msg.task_id) == ("dot", "blocked", "b")
        assert "Acer_Dispatcher" in msg.body
    await _state("b", "unblocked")
    await _state("b", "blocked")
    assert await wd.dispatch_blocked(late + timedelta(seconds=10)) == ["b"]


async def test_pauses_waits_work_and_backlog(sqlite_db):
    now = utc_naive_now()
    with legacy_jira_cards():
        for key in ("p", "w", "d", "a", "b", "SINOS-1", "jira", "recover"):
            await _block(key)
    await _state("p", "paused")
    async with get_session() as db:
        for row in await db.scalars(select(RoomTaskRow)):
            row.responsible = "Acer_Vera"
            row.next_checkpoint_at = now + timedelta(hours=2)
            if row.task_id == "w":
                row.waiting_until = now + timedelta(hours=1)
            if row.task_id == "d":
                row.waiting_decision_owner = "owner"
            if row.task_id == "jira":
                row.project = "IT STEP"
            if row.task_id == "recover":
                row.recovery_hold = True
    late = now + timedelta(minutes=8)
    assert len(await wd.dispatch_blocked(late)) == 1
    assert len(await wd.dispatch_blocked(late + timedelta(minutes=1))) == 1
    assert not await wd.dispatch_blocked(late + timedelta(minutes=2))
    async with get_session() as db:
        assert set(await db.scalars(select(RoomMessageRow.task_id))) == {"a", "b"}
        for row in await db.scalars(select(RoomTaskRow)):
            assert row.responsible == "Acer_Vera"
            assert row.next_checkpoint_at == now + timedelta(hours=2)


async def test_direct_release_and_rollback(sqlite_db, monkeypatch):
    await tasks.claim(room="main", task_id="r", agent="claude", lease_seconds=3600)
    await tasks.release(room="main", task_id="r", agent="claude", fencing_token=1, status="blocked")
    late = utc_naive_now() + timedelta(minutes=3)

    async def fail(*args, **kwargs):
        raise RuntimeError("rollback")

    with monkeypatch.context() as patch:
        patch.setattr(wd, "add_message", fail)
        with pytest.raises(RuntimeError, match="rollback"):
            await wd.dispatch_blocked(late)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "r"))
        assert row.responsible is None and row.next_checkpoint_at is None
    assert await wd.dispatch_blocked(late) == ["r"]
    assert not await wd.dispatch_blocked(late + timedelta(minutes=30))
