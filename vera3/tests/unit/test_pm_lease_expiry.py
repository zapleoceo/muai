"""The PM sweep must decide on expired work using the current lease."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from dashboard import pm_supervision as pm
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.room import task_progress, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ROOM = "main"


async def test_expiry_is_due_on_first_sweep_with_one_checkpoint(sqlite_db: Any) -> None:
    key = "pm-at-expiry"
    await tasks.claim(room=ROOM, task_id=key, agent="claude", lease_seconds=600)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, key))
        end = row.lease_until

    assert not await pm.reconcile_office(end - timedelta(seconds=1))
    assert await pm.reconcile_office(end) == [key]
    assert not await pm.reconcile_office(end + timedelta(seconds=1))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, key))
        event = (await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == "watchdog_action"
        ))).one()
        assert event.data["state"] == "lease_expired"
        assert row.responsible and event.data["responsible"] == row.responsible
        assert row.next_checkpoint_at and row.next_checkpoint_at > end
        assert event.data["due"] == row.next_checkpoint_at.isoformat()
        assert len(list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == key)))) == 1


async def test_new_claim_between_pm_scan_and_lock_fences_late_progress(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "pm-reclaimed"
    old = await tasks.claim(room=ROOM, task_id=key, agent="claude", lease_seconds=600)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, key))
        row.lease_until = utc_naive_now() - timedelta(seconds=1)

    signal = pm._signal

    async def reclaim_then_signal(*args: Any, **kwargs: Any) -> bool:
        await tasks.claim(room=ROOM, task_id=key, agent="codex", lease_seconds=600)
        return await signal(*args, **kwargs)

    monkeypatch.setattr(pm, "_signal", reclaim_then_signal)
    assert not await pm.reconcile_office()
    with pytest.raises(tasks.StaleLease):
        await task_progress.progress(room=ROOM, task_id=key, agent="claude",
                                     fencing_token=old["fencing_token"], result="late")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, key))
        assert row.lease_holder == "codex"
        assert row.fencing_token == old["fencing_token"] + 1
        assert not await db.scalar(select(RoomMessageRow.id).where(RoomMessageRow.task_id == key))
        assert not await db.scalar(select(RoomTaskEventRow.id).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == "watchdog_action"
        ))
