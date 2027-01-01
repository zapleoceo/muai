"""Owner pauses take precedence over expired waits and leases."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_wait_kit import KEY, _open, _pickup, _tick
from sqlalchemy import select
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.room import (
    owner_actions,
    owner_task_actions,
    task_progress,
    tasks,
    watchdog,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("timer", ["expired", "absent", "snooze"])
@pytest.mark.parametrize("status", ["open", "in_progress", "blocked"])
async def test_owner_pause_survives_old_wait_lease_and_checkpoint(
    sqlite_db, monkeypatch, timer: str, status: str
) -> None:
    from vera_shared.room.owner_block import BY_OWNER, pause_state
    from vera_shared.room.wait_expiry import _expire_wait

    await _open(sqlite_db)
    if timer == "snooze":
        await owner_task_actions.snooze_by_owner(
            room="main", task_id=KEY[1], reason="срок", span=timedelta(seconds=60)
        )
    await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="до решения")
    now = utc_naive_now() + timedelta(days=7)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.status, row.auto_pickup = status, False
        row.lease_until = row.next_checkpoint_at = utc_naive_now() - timedelta(days=1)
        row.waiting_until = None if timer == "absent" else row.lease_until
        row.waiting_reason, row.waiting_decision_owner = "старое ожидание", "owner"
        before = (row.status, row.auto_pickup, row.lease_holder, row.fencing_token,
                  row.waiting_until, row.waiting_reason, row.waiting_decision_owner)
    for _ in range(2):
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, KEY, with_for_update=True)
            assert not await _expire_wait(db, row, now)
        assert not await _tick(monkeypatch, now)
        assert not await watchdog.check_task(*KEY, now)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        assert (row.status, row.auto_pickup, row.lease_holder, row.fencing_token,
                row.waiting_until, row.waiting_reason, row.waiting_decision_owner) == before
        assert (await pause_state(db, *KEY))[BY_OWNER]
        events = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.room == KEY[0], RoomTaskEventRow.task_id == KEY[1]
        )))
        assert not {"resumed", "handoff_offer", "reminder", "lease_expired"} & {e.kind for e in events}
        assert not any(e.agent == "watchdog" for e in events)
    result = await owner_task_actions.continue_by_owner(
        room="main", task_id=KEY[1], reason="новое решение: продолжить"
    )
    assert result["changed"] and result["status"] == "open" and result["auto_pickup"]
    async with sqlite_db() as db:
        assert not (await pause_state(db, *KEY))[BY_OWNER]
    assert (await tasks.claim(
        room="main", task_id=KEY[1], agent="codex", lease_seconds=60
    ))["status"] == "in_progress"


@pytest.mark.parametrize("kind", ["snooze", "worker_wait"])
async def test_dated_waits_still_expire(sqlite_db, monkeypatch, kind: str) -> None:
    from vera_shared.room.task_wait import wait

    fence = await _open(sqlite_db)
    if kind == "snooze":
        await owner_task_actions.snooze_by_owner(
            room="main", task_id=KEY[1], reason="позже", span=timedelta(seconds=-60)
        )
        await task_progress.set_state(
            room="main", task_id=KEY[1], agent="claude", fencing_token=fence,
            state="paused", reason="временная пауза исполнителя"
        )
    else:
        await wait(room="main", task_id=KEY[1], agent="claude", fencing_token=fence,
                   until_seconds=60, reason="жду внешний сервис")
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.lease_until = now - timedelta(seconds=1)
    before_deadline = now - timedelta(minutes=2) if kind == "snooze" else now
    assert not await _tick(monkeypatch, before_deadline)
    await _pickup(sqlite_db, monkeypatch, now + timedelta(hours=3))


async def test_open_pm_question_survives_timeout_and_prior_requeue(sqlite_db, monkeypatch):
    from vera_shared.room.question_wait import question_waiting

    await _open(sqlite_db)
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.status = "blocked"
        row.lease_until = row.waiting_until = now - timedelta(minutes=1)
        db.add(RoomTaskQuestionRow(room=KEY[0], task_id=KEY[1], asked_by="pm",
                                   question="Какой вход разрешён?", asked_at=now - timedelta(days=1)))
        db.add(RoomTaskEventRow(room=KEY[0], task_id=KEY[1], kind="watchdog_action",
                                source_kind="service", agent="watchdog", data={"action": "pm_requeue"}))
    for _ in range(2):
        assert not await _tick(monkeypatch, now)
    async with sqlite_db() as db:
        assert await db.scalar(select(question_waiting(*KEY)))
        assert (await db.get(RoomTaskRow, KEY)).status == "blocked"
