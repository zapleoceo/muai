"""Executor capacity is never a dependency of a transferable Room card."""
from datetime import timedelta

import pytest
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import select
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.room import task_queue, task_wait, tasks
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.source_kind import AGENT
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.timeutil import utc_naive_now

KEY = ("main", "capacity")
REASON = "Сброс лимита Claude на сервере 24.12 20:00 UTC"


@pytest.mark.parametrize("reason", [REASON, "executor_quota", "the limit of the session",
                                    "Ждёт лимита подписки до 25.12 03:00"])
def test_capacity_only(reason):
    assert quota_only(reason)


@pytest.mark.parametrize("reason", [REASON + " и согласие DOT", "Сутки проверки после сброса Claude",
                                    "Ждёт ответа владельца", "CI", None])
def test_real_or_uncertain_dependency(reason):
    assert not quota_only(reason)


async def _open(*, auto_pickup=True):
    await tasks.open_task(room=KEY[0], task_id=KEY[1], agent="dot", title="Verification",
                          paths=[], project="muai", auto_pickup=auto_pickup)
    held = await tasks.claim(room=KEY[0], task_id=KEY[1], agent="claude", lease_seconds=600)
    return {"room": KEY[0], "task_id": KEY[1], "agent": "claude", "fencing_token": held["fencing_token"]}


@pytest.mark.asyncio
async def test_capacity_releases_for_second_agent(sqlite_db):
    held = await _open()
    result = await task_wait.wait(**held, until_seconds=3600, reason=REASON)
    assert result["status"] == "open" and result["lease_holder"] is None
    assert result["waiting_until"] is None and result["auto_pickup"]
    other = await task_queue.next_task(room=KEY[0], agent="codex", project="muai",
                                       session="second", account="other", lease_seconds=600)
    assert other and other["task_id"] == KEY[1] and other["fencing_token"] > held["fencing_token"]


@pytest.mark.asyncio
async def test_manual_card_keeps_holder_and_timer(sqlite_db):
    held = await _open(auto_pickup=False)
    result = await task_wait.wait(**held, until_seconds=3600, reason=REASON)
    assert result["status"] == "in_progress" and result["lease_holder"] == "claude"
    assert result["waiting_until"] and result["waiting_reason"] == REASON
    assert not result["auto_pickup"]
    assert not await free_ready_cards(utc_naive_now())
    with pytest.raises(TaskBusy, match="manual-pickup"):
        await tasks.release(**held, status="open", executor_quota_seconds=3600)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        assert row.lease_holder == "claude" and row.waiting_reason == REASON


@pytest.mark.asyncio
async def test_real_dependency_is_not_lost(sqlite_db):
    held = await _open()
    await task_wait.wait(**held, until_seconds=3600, reason="collect metrics")
    result = await task_wait.wait(**held, until_seconds=600, reason="executor_quota")
    assert result["status"] == "open" and result["waiting_reason"] == "collect metrics"
    assert result["waiting_until"]


@pytest.mark.asyncio
async def test_requested_ci_is_never_read_as_quota(sqlite_db, monkeypatch):
    async def unpinned(**_):
        return None

    monkeypatch.setattr(task_wait, "pin", unpinned)
    held = await _open()
    ci = {"repo": "muai", "pr": 7, "check": "test"}
    with pytest.raises(ValueError, match="one event"):
        await task_wait.wait(**held, until_seconds=3600, reason=REASON, ci=ci)
    result = await task_wait.wait(**held, until_seconds=3600, reason="CI", ci=ci)
    assert result["status"] == "in_progress" and result["wait_hint"] == task_wait.NO_CI
    assert not await free_ready_cards(utc_naive_now())
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.lease_until = utc_naive_now() - timedelta(minutes=1)
        await db.commit()
    assert not await free_ready_cards(utc_naive_now())


@pytest.mark.asyncio
async def test_legacy_wait_recovers_only_without_live_lease(sqlite_db):
    held = await _open()
    await task_wait.wait(**held, until_seconds=3600, reason="old timer")
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.waiting_reason = REASON
        await db.commit()
    assert not await free_ready_cards(now)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.lease_until = now - timedelta(seconds=1)
        await db.commit()
    assert await free_ready_cards(now) == [KEY[1]]
    assert not await free_ready_cards(now)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        assert row.status == "open" and row.waiting_until is None and row.lease_holder is None


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [True, False])
async def test_pause_is_instance_local_not_task_wide(sqlite_db, own):
    first = await register_instance(principal="claude", label="account-a")
    other = await register_instance(principal="claude", label="account-b")
    async with sqlite_db() as db:
        for i, handle in enumerate((first, other)):
            db.add(OfficeExecutorRow(executor_id=handle["instance_id"], principal="claude",
                                     runtime="Room MCP", machine=f"test-{i}", account=f"account-{i}",
                                     status="ready", epoch=handle["epoch"]))
        await db.commit()
    await tasks.open_task(room=KEY[0], task_id=KEY[1], agent="dot", title="Verification",
                          paths=[], project="muai", auto_pickup=True)
    held = await tasks.claim(room=KEY[0], task_id=KEY[1], agent="claude", lease_seconds=600,
                             instance=first["instance"])
    await task_wait.wait(room=KEY[0], task_id=KEY[1], agent="claude",
                         fencing_token=held["fencing_token"], instance=first["instance"],
                         until_seconds=3600, reason="executor_quota" if own else REASON)
    async with sqlite_db() as db:
        a = await db.get(OfficeExecutorRow, first["instance_id"])
        b = await db.get(OfficeExecutorRow, other["instance_id"])
        assert bool(a.paused_until and a.paused_until > utc_naive_now()) == own
        assert b.paused_until is None
    if own:
        with pytest.raises(TaskBusy, match="на паузе"):
            await tasks.claim(room=KEY[0], task_id=KEY[1], agent="claude", lease_seconds=600,
                              instance=first["instance"])
    picked = await tasks.claim(room=KEY[0], task_id=KEY[1], agent="claude", lease_seconds=600,
                               instance=other["instance"])
    assert picked["holder_instance"] == other["instance_id"]

@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_proven_legacy_parked_quota_can_be_requeued(sqlite_db, resumed):
    held = await _open()
    await task_wait.wait(**held, until_seconds=3600, reason="legacy timer")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        wait = await db.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.room == KEY[0], RoomTaskEventRow.task_id == KEY[1],
            RoomTaskEventRow.kind == "waiting"))
        # Simulate a wait written by the old version, while the holder was parked.
        wait.text, row.waiting_reason = REASON, REASON
        wait.source_kind = AGENT
        if resumed:
            db.add(RoomTaskEventRow(room=KEY[0], task_id=KEY[1], kind="heartbeat",
                                    agent=held["agent"], fencing_token=held["fencing_token"]))
        await db.commit()
    got = await free_ready_cards(utc_naive_now())
    assert got == ([] if resumed else [KEY[1]])
    if not resumed:
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, KEY)
            assert row.status == "open" and row.lease_holder is None and row.waiting_until is None
            assert row.fencing_token > held["fencing_token"]
        with pytest.raises(StaleLease):
            await task_wait.wait(**held, until_seconds=600, reason="genuine dependency")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "Ожидается подтверждение серверного маршрута Claude Cloud",
    "executor_quota: запуск Kimi после подтверждения запаса подписки",
    "Ожидается подтверждение нативного маршрута Codex Cloud",
])
async def test_manual_model_wait_survives_release_and_deadline(sqlite_db, reason):
    held = await _open(auto_pickup=False)
    await task_wait.wait(**held, until_seconds=60, reason=reason)
    released = await tasks.release(**held, status="blocked")
    assert released["lease_holder"] is None
    assert released["waiting_reason"] == reason
    assert released["waiting_until"]
    for hours in (0, 1, 2):
        assert not await free_ready_cards(utc_naive_now() + timedelta(hours=hours))
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        assert row.status == "blocked" and not row.auto_pickup
        assert row.waiting_reason == reason and row.waiting_decision_owner is None
        assert not await db.scalar(select(RoomTaskQuestionRow.qid).where(
            RoomTaskQuestionRow.room == KEY[0], RoomTaskQuestionRow.task_id == KEY[1]))
