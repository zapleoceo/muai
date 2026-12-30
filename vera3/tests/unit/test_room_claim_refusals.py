"""Refused claims return their error without changing the card journal."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_quota_helpers import _held
from sqlalchemy import select, update
from test_office_batch_queue import _add
from test_office_self_pickup import _join
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _refused(handle, key="a1"):
    with pytest.raises(tasks.TaskBusy) as refused:
        await tasks.claim(room="main", task_id=key, agent="codex", lease_seconds=60, instance=handle)
    return str(refused.value)


async def _said(db):
    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "watchdog_action").order_by(RoomTaskEventRow.id)))


async def _busy(db):
    await _add(db, _held("a1", await _join("Holder"), fencing_token=1))
    return await _join("One", "codex")


async def test_refusal_returns_error_without_event(sqlite_db) -> None:
    one = await _busy(sqlite_db)
    reason = await _refused(one)
    assert reason
    assert not await _said(sqlite_db)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "a1"))
    assert (row.lease_holder, row.fencing_token) == ("dot", 1)


async def test_repeated_refusals_stay_silent_after_renewal(sqlite_db) -> None:
    one = await _busy(sqlite_db)
    await _refused(one)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(lease_until=utc_naive_now() + timedelta(hours=3)))
    await _refused(one)
    assert not await _said(sqlite_db)
    await _refused(await _join("Two", "codex"))
    assert not await _said(sqlite_db)
    await _refused(one)
    assert not await _said(sqlite_db)
