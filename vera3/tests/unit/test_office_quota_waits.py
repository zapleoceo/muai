"""Time without quota does not use up the wait of a card, and its offer goes out by itself when the quota is back."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from office_e4_synthetic import router
from test_office_broker_executor import (  # noqa: F401
    FakeBroker,
    _offered,
    _ready,
    _row,
    env,
)
from test_office_broker_retry import KEY, _age, _due, _events
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch import quota_waits, retry, retry_repo
from vera_shared.office.waiting_cards import _reason
from vera_shared.room import task_wait, tasks

pytestmark = pytest.mark.asyncio


async def _refused_once(db, reason: str = "quota"):
    """The executor had the offer and gave it back for a reason that passes."""
    broker = FakeBroker()
    ex = await _ready(db, broker)
    broker.capacity_refusal = reason
    await _offered(db, ex)
    broker.capacity_refusal = None
    ex._claim_at = 0.0
    await ex.tick()
    await _due(db)
    return ex


async def _waits(db) -> list[bool]:
    return [data["waits"] for data in await _events(db, "watchdog_action", action=retry_repo.NO_QUOTA)]


async def _why(db) -> str | None:
    async with db() as s:
        return await _reason(s, await s.get(RoomTaskRow, KEY), False)


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_quota_refusal_stays_queued_even_without_the_mode(sqlite_db, env, monkeypatch, mode) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    ex = await _refused_once(sqlite_db)
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == []
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = ["office"]
    assert await retry.retry_pass(router()) == 1


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_nonquota_refusal_stays_queued_after_a_day(sqlite_db, env, monkeypatch, mode) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    ex = await _refused_once(sqlite_db, reason="disabled")
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = ["office"]
    assert await retry.retry_pass(router()) == 1


async def test_a_claim_ends_the_time_too(sqlite_db) -> None:
    start = datetime(2026, 12, 1)
    async with sqlite_db() as s:
        s.add(RoomTaskRow(room="main", task_id="t1", created_by="dima", status="open", fencing_token=0, paths=[]))
        for hour, kind, data in ((0, "watchdog_action", {"action": retry_repo.NO_QUOTA, "waits": True}),
                                 (2, "claimed", None),
                                 (3, "watchdog_action", {"action": retry_repo.NO_QUOTA, "waits": False}),
                                 (5, "watchdog_action", {"action": retry_repo.NO_QUOTA, "waits": True})):
            s.add(RoomTaskEventRow(room="main", task_id="t1", kind=kind, agent="dot", fencing_token=0,
                                   at=start + timedelta(hours=hour), data=data))
            await s.flush()
        assert await quota_waits.periods(s, "main", "t1") == (
            (start, start + timedelta(hours=2)), (start + timedelta(hours=5), quota_waits.OPEN))


async def _busy(ex, broker) -> None:
    broker.projects, ex._claim_at = frozenset(), 0.0
    await ex.tick()


@pytest.mark.parametrize("mode", ["off", "on"])
async def test_expired_holder_wait_does_not_end_automatic_selection(sqlite_db, env, monkeypatch, mode) -> None:  # noqa: F811
    """An expired wait and another day without a free project never stop selection."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")  # the quota of the session is not the subject here
    ex = await _refused_once(sqlite_db)
    card = await tasks.claim(room="main", task_id="t1", agent="dot", lease_seconds=600)
    held = {"room": "main", "task_id": "t1", "agent": "dot", "fencing_token": card["fencing_token"]}
    await task_wait.wait(**held, until_seconds=30 * 3600, reason="external dependency")
    await tasks.release(**held, status="open")
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    await _busy(ex, ex._broker)

    async def _later(**hours) -> str | None:
        await _age(sqlite_db, timedelta(**hours))
        async with sqlite_db() as s:
            row = await s.get(RoomTaskRow, KEY)
            if row.waiting_until:
                row.waiting_until -= timedelta(**hours)
        assert await retry.retry_pass(router()) == 0
        return (await _row(sqlite_db, RoomTaskRow, KEY)).note

    assert await _later(hours=30, minutes=1) is None
    assert await _later(hours=23) is None
    assert await _later(hours=1) is None
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = ["office"]
    assert await retry.retry_pass(router()) == 1


async def test_lifted_block_keeps_the_card_queued_after_a_day(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    """A lifted block remains eligible for an offer even after a day without a free project."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")
    ex = await _refused_once(sqlite_db)
    card = await tasks.claim(room="main", task_id="t1", agent="dot", lease_seconds=600)
    held = {"room": "main", "task_id": "t1", "agent": "dot", "fencing_token": card["fencing_token"]}
    await task_wait.wait(**held, until_seconds=7 * 86400, reason="external dependency")
    assert (await tasks.release(**held, status="blocked"))["waiting_until"] is None
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, KEY)).status = "open"
        s.add(RoomTaskEventRow(room="main", task_id="t1", kind="unblocked", agent="office", source_kind="service",
                               fencing_token=card["fencing_token"], data={"requeue": "answer"}))
    await _busy(ex, ex._broker)
    await _age(sqlite_db, timedelta(hours=25))
    assert await retry.retry_pass(router()) == 0
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = ["office"]
    assert await retry.retry_pass(router()) == 1






async def test_old_quota_notice_without_wait_flag_is_not_a_period(sqlite_db) -> None:
    async with sqlite_db() as session:
        row = RoomTaskRow(room="main", task_id="legacy", created_by="dima", paths=[])
        session.add(row)
        session.add(RoomTaskEventRow(room="main", task_id="legacy", kind="watchdog_action",
                                    data={"action": "no_quota"}))
        await session.flush()
        assert await quota_waits.periods(session, "main", "legacy") == ()
        await quota_waits.close(session, row)
