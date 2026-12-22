"""Самоподбор: заблокированная карточка и молчащая живая аренда дают по одному сигналу."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.watchdog_blocked import dispatch_blocked
from sqlalchemy import select
from test_inbox_dispatch import add
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office import self_pickup
from vera_shared.room import task_progress, tasks, watchdog
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MIN = timedelta(minutes=1)
LEASE_S = 7200


async def _held(db, key="t", project="muai"):
    await add(db, RoomTaskRow(room="main", task_id=key, created_by="dima", project=project,
                              auto_pickup=True))
    await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=LEASE_S)


async def _block(db, project="muai"):
    await _held(db, project=project)
    await task_progress.set_state(room="main", task_id="t", agent="claude", fencing_token=1,
                                  state="blocked", reason="нет доступа")


async def _card(db):
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", "t"))


async def _messages(db):
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow)))


async def _silent_passes(minutes):
    now = utc_naive_now()
    return [a for m in minutes for a in await watchdog.check_task("main", "t", now + m * MIN)]


async def test_blocked_card_gets_one_signal(sqlite_db):
    await _block(sqlite_db)
    late = utc_naive_now() + 2 * MIN
    assert await dispatch_blocked(late) == ["t"]
    for hours in (0, 1, 30):
        assert not await dispatch_blocked(late + timedelta(hours=hours))
    (message,) = await _messages(sqlite_db)
    assert (message.task_id, message.status) == ("t", "blocked")
    row = await _card(sqlite_db)
    assert row.status == "blocked" and row.responsible is None and row.next_checkpoint_at is None


@pytest.mark.parametrize("discipline", ["shadow", "on"])
async def test_live_lease_without_progress_gets_one_signal(sqlite_db, monkeypatch, discipline):
    monkeypatch.setenv("OFFICE_DISCIPLINE", discipline)
    await _held(sqlite_db)
    (action,) = await _silent_passes((5, 20, 40, 60, 100))
    assert action.data["action"] == "checkpoint"
    (message,) = await _messages(sqlite_db)
    assert (message.to_agent, message.task_id) == ("claude", "t")
    assert (await _card(sqlite_db)).lease_holder == "claude"


async def test_other_project_is_escalated_as_before(sqlite_db):
    await _held(sqlite_db, project="vera")
    actions = await _silent_passes((20, 40, 60))
    assert [a.data["action"] for a in actions] == ["checkpoint", "escalate"]
    assert len(await _messages(sqlite_db)) == 2


async def test_blocked_card_of_other_project_is_assigned_as_before(sqlite_db, monkeypatch):
    monkeypatch.setenv(self_pickup.ENV, "")
    await _block(sqlite_db)
    late = utc_naive_now() + 2 * MIN
    assert await dispatch_blocked(late) == ["t"]
    row = await _card(sqlite_db)
    assert row.responsible and row.next_checkpoint_at == late + 15 * MIN


async def test_free_card_gets_no_signal(sqlite_db):
    await add(sqlite_db, RoomTaskRow(room="main", task_id="t", created_by="dima", project="muai",
                                     auto_pickup=True))
    late = utc_naive_now() + timedelta(hours=5)
    assert await watchdog.check_task("main", "t", late) == []
    assert not await dispatch_blocked(late) and not await _messages(sqlite_db)
