"""Expired waits reach a real next-task pickup without a human unblock."""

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
from vera_shared.office.executors.broker_marks import UNREAD_MAX_S, unresolved
from vera_shared.office.executors.broker_return_state import PickupReturns
from vera_shared.office.sla import sla_report
from vera_shared.room import owner_actions, questions, task_progress, tasks
from vera_shared.room.owner_block import owner_wait
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio




@pytest.mark.parametrize(
    "state",
    ["recovery_hold", "holder_pause", "owner_pause", "question", "owner", "dima"],
)
async def test_expired_wait_reaches_pickup(sqlite_db, monkeypatch, state) -> None:
    fence = await _open(sqlite_db)
    if state == "question":
        await questions.ask(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            question="Нужна проверка PM",
        )
    elif state == "owner_pause":
        await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="позже")
    elif state == "holder_pause":
        await task_progress.set_state(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            state="paused",
            reason="проверить",
        )
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.waiting_until = utc_naive_now() - timedelta(seconds=1)
        row.lease_until = row.waiting_until
        if state == "recovery_hold":
            row.recovery_hold = True
        if state in {"owner", "dima"}:
            row.waiting_decision_owner = state
            assert owner_wait(row)
    await _pickup(sqlite_db, monkeypatch, utc_naive_now())
    if state == "question":
        async with sqlite_db() as session:
            question = await session.scalar(select(RoomTaskQuestionRow))
            assert question.status == "withdrawn" and question.ack_by is None


@pytest.mark.parametrize("state", ["recovery_hold", "owner_pause", "question"])
async def test_legacy_wait_without_timer_has_bounded_lifetime(
    sqlite_db, monkeypatch, state
) -> None:
    fence = await _open(sqlite_db)
    if state == "owner_pause":
        await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="позже")
    if state == "question":
        await questions.ask(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            question="Проверка",
        )
    async with sqlite_db() as session:
        (await session.get(RoomTaskRow, KEY)).recovery_hold = state == "recovery_hold"
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(hours=3))


@pytest.mark.parametrize("state", ["submitting", "started"])
async def test_abandoned_broker_mark_closes_and_reaches_pickup(
    sqlite_db, monkeypatch, state
) -> None:
    from vera_shared.room.task_events import record_event

    fence = await _open(sqlite_db)
    async with sqlite_db() as session:
        (await session.get(RoomTaskRow, KEY)).status = "blocked"
        await record_event(
            session,
            room="main",
            task_id=KEY[1],
            kind="claimed",
            agent="broker-codex",
            fencing_token=fence,
        )
        await record_event(
            session,
            room="main",
            task_id=KEY[1],
            kind="released",
            agent="broker-codex",
            fencing_token=fence,
            text="Неясный прогон",
            data={"status": "blocked"},
        )
        await record_event(
            session,
            room="main",
            task_id=KEY[1],
            kind="progress",
            agent="broker-codex",
            fencing_token=fence,
            data={"broker_run": {"state": state, "key": "deadline-run", "run_id": 9}},
        )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(seconds=UNREAD_MAX_S + 60))
    async with sqlite_db() as session:
        assert not await unresolved(session, *KEY)
        marks = list(
            await session.scalars(
                select(RoomTaskEventRow)
                .where(RoomTaskEventRow.kind == "progress")
                .order_by(RoomTaskEventRow.id)
            )
        )
        assert marks[-1].data["broker_run"]["state"] == "checked"


async def test_plain_block_is_requeued_without_a_dependency(
    sqlite_db, monkeypatch
) -> None:
    fence = await _open(sqlite_db)
    await tasks.release(
        room="main",
        task_id=KEY[1],
        agent="claude",
        fencing_token=fence,
        status="blocked",
        note="Исполнитель не смог продолжить",
    )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(minutes=2))


async def test_live_foreign_lease_is_not_replaced(sqlite_db, monkeypatch) -> None:
    await _open(sqlite_db)
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.waiting_until = utc_naive_now() - timedelta(seconds=1)
        row.status = "blocked"
    assert not await _tick(monkeypatch, utc_naive_now())
    async with sqlite_db() as session:
        assert (await session.get(RoomTaskRow, KEY)).lease_holder == "claude"


async def test_rework_count_does_not_close_pickup() -> None:
    past = PickupReturns(rework=True, reworks=100)
    assert past.refusal("broker-codex", utc_naive_now()) is None
    assert "100" in past.rework_brief().brief


async def test_capture_target_is_one_minute() -> None:
    assert sla_report([15, 59, 60, 61]).within_target == 3


