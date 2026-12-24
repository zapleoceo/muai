"""Time without quota does not use up the wait of a card, and its offer goes out by itself when the quota is back."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from office_e4_synthetic import open_task, router
from sqlalchemy import select
from test_office_broker_executor import (  # noqa: F401
    FakeBroker,
    _offered,
    _ready,
    _row,
    env,
)
from test_office_broker_retry import KEY, _age, _due, _events, _offers
from test_office_offer_quota import quota  # noqa: F401
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.batch_quota import UNKNOWN, Left
from vera_shared.office.dispatch import live, quota_waits, retry, retry_repo
from vera_shared.office.waiting_cards import NO_SERVER_QUOTA, _reason

pytestmark = pytest.mark.asyncio
EMPTY = [Left(0, "reserve"), Left(0, "shared"), UNKNOWN]


async def _refused_once(db):
    """The executor had the offer and gave it back for a reason that passes."""
    broker = FakeBroker()
    ex = await _ready(db, broker)
    broker.capacity_refusal = "quota"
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


@pytest.mark.parametrize("left", EMPTY, ids=lambda left: left.why)
async def test_two_days_without_quota_do_not_stop_the_offers(sqlite_db, env, quota, left) -> None:  # noqa: F811
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = left
    for _ in range(4):
        assert await retry.retry_pass(router()) == 0
        await _age(sqlite_db, timedelta(hours=12))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True]  # one entry for the whole time, not one a pass
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    assert await _why(sqlite_db) == NO_SERVER_QUOTA
    async with sqlite_db() as s:
        text = await s.scalar(select(RoomTaskEventRow.text).where(RoomTaskEventRow.text == quota_waits.STARTED))
    assert "запаса подписки" in text
    quota.clear()
    assert await retry.retry_pass(router()) == 1
    assert [offer.state for offer in await _offers(sqlite_db)] == ["declined", "sent"]
    assert await _why(sqlite_db) != NO_SERVER_QUOTA


async def test_a_day_without_an_executor_still_ends_the_offers(sqlite_db, env, quota) -> None:  # noqa: F811
    """Only the time without quota is taken off. The rest of the wait runs as before."""
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = UNKNOWN
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    quota.clear()
    async with sqlite_db() as s:  # the quota is back, but the executor has no free project now
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True, False]
    await _age(sqlite_db, timedelta(hours=23))
    assert await retry.retry_pass(router()) == 0
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    await _age(sqlite_db, timedelta(hours=2))
    assert await retry.retry_pass(router()) == 0
    note = (await _row(sqlite_db, RoomTaskRow, KEY)).note
    assert note.startswith(retry_repo.GAVE_UP) and "нет уже 25 ч" in note and "времени без запаса подписки" in note


async def test_a_card_never_offered_for_lack_of_quota_gets_its_offer(sqlite_db, env, quota) -> None:  # noqa: F811
    """`OFFICE_OFFER_MISSED` is off: without the entry nobody would look at this card after its first rounds."""
    ex = await _ready(sqlite_db, FakeBroker())
    quota[ex.holder.instance_id] = UNKNOWN
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True] and not await _offers(sqlite_db)
    quota.clear()
    assert await retry.retry_pass(router()) == 1


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_without_the_mode_nothing_is_written(sqlite_db, env, quota, monkeypatch, mode) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = UNKNOWN
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == []
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note.startswith(retry_repo.GAVE_UP)


async def test_switched_off_the_open_time_ends(sqlite_db, env, quota, monkeypatch) -> None:  # noqa: F811
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = UNKNOWN
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True, False]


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
