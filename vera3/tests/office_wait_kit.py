"""Expired waits reach a real next-task pickup without a human unblock."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_self_pickup
from vera_shared.db.models_room import (
    RoomTaskRow,
)
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.room import task_queue, tasks

KEY = ("main", "deadline")


async def _open(db: Any) -> int:
    claimed = await tasks.claim(
        room=KEY[0], task_id=KEY[1], agent="claude", lease_seconds=60
    )
    async with db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.project, row.auto_pickup = "muai", True
    return claimed["fencing_token"]


async def _tick(monkeypatch: pytest.MonkeyPatch, now: datetime) -> list[str]:
    monkeypatch.setattr(pm_self_pickup, "refresh_release_waits", AsyncMock())
    monkeypatch.setattr(
        pm_self_pickup, "next_verdict", AsyncMock(return_value=(None, []))
    )
    return await pm_self_pickup.free_ready_cards(now)


async def _pickup(db: Any, monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    assert await _tick(monkeypatch, now) == [KEY[1]]
    assert await _tick(monkeypatch, now) == []
    async with db() as session:
        row = await session.get(RoomTaskRow, KEY)
        assert row.status == "open" and row.lease_holder is None
        assert row.waiting_until is None and not row.recovery_hold
        assert (await pickup_returns(session, *KEY)).refusal(
            "broker-codex", now
        ) is None
    taken = await task_queue.next_task(
        room="main",
        agent="codex",
        project="muai",
        lease_seconds=60,
        session=None,
        account=None,
    )
    assert taken and taken["task_id"] == KEY[1]


