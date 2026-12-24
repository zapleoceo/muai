"""Последний ответ брокера об учётке в базе (broker_account_store): пишет бот, читает сервер MCP."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import SyntheticAccess
from test_office_broker_executor import MODEL, PRINCIPAL, _row, env  # noqa: F401
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.executors.broker_account_store import (
    ACCOUNT_KEY,
    read_broker_accounts,
)
from vera_shared.office.executors.broker_adapter import BrokerExecutor
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.executors.broker_port import (
    BrokerAbsentWindow,
    BrokerAccount,
    BrokerQuotaWindow,
)
from vera_shared.office.executors.broker_quota import (
    CAPACITY_FRESH,
    CLOCK_SKEW,
    quota_key,
)
from vera_shared.office.executors.broker_scale import ScaleBoard, ScaleSettings
from vera_shared.office.pm_presence import ARCHIVED_KEY
from vera_shared.room.lease_instances import register_instance

pytestmark = pytest.mark.asyncio
MARK = "a1" * 8


def _account(used: float = 40.0) -> BrokerAccount:
    now = datetime.now(UTC)
    return BrokerAccount("owner", "me@example.com", (
        BrokerQuotaWindow("5h", used, (now + timedelta(hours=2)).isoformat(), now.isoformat()),),
        absent_windows=(BrokerAbsentWindow("week", now.isoformat()),), fingerprint=MARK)


async def _started(broker: FakeBroker, mode: str) -> BrokerExecutor:
    (worker,) = parse_workers(f"{PRINCIPAL}=claude:{MODEL}@owner")
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess(), board=ScaleBoard(
        ScaleSettings(mode=mode), sampler=lambda: None))
    await ex.register()
    await ex.tick()
    return ex


async def _read(db, now: datetime | None = None):
    async with db() as s:
        return await read_broker_accounts(s, now)


async def _info(db, ex: BrokerExecutor) -> dict:
    return (await _row(db, RoomLeaseInstanceRow, ex.holder.instance_id)).client_info


@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_the_answer_is_read_back_without_the_plan(sqlite_db, env, mode) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, mode)
    stored = (await _read(sqlite_db))[PRINCIPAL]
    assert stored.instance_id == ex.holder.instance_id and stored.login == ("claude", "owner")
    assert stored.last_account == replace(broker.account, plan=None)
    assert stored.capacity_at == ex.capacity_at
    assert quota_key(stored, datetime.now(UTC)) == ("claude", MARK)
    assert "@" not in str((await _info(sqlite_db, ex))[ACCOUNT_KEY])


async def test_off_stores_nothing(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "off")
    assert ACCOUNT_KEY not in await _info(sqlite_db, ex) and await _read(sqlite_db) == {}


async def test_an_old_or_future_answer_leaves_the_subscription_unknown(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "on")
    second = timedelta(seconds=1)
    for now in (ex.capacity_at + CAPACITY_FRESH + second, ex.capacity_at - CLOCK_SKEW - second):
        stored = (await _read(sqlite_db, now))[PRINCIPAL]
        assert stored.last_account is None and quota_key(stored, now) is None
        assert stored.login == ("claude", "owner")
    assert (await _read(sqlite_db, ex.capacity_at + CAPACITY_FRESH))[PRINCIPAL].last_account


async def test_a_change_is_stored_at_once_and_the_same_answer_seldom(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "on")

    async def answered() -> datetime:
        ex._claim_at, ex._account_at = 0.0, float("-inf")  # прошло CLAIM_EVERY_S
        await ex.tick()
        return (await _read(sqlite_db))[PRINCIPAL].capacity_at

    first = ex.capacity_at
    assert await answered() == first < ex.capacity_at
    broker.account = _account(55.0)
    assert await answered() == ex.capacity_at
    assert (await _read(sqlite_db))[PRINCIPAL].last_account.quota_windows[0].percent_used == 55.0


async def test_an_unfamiliar_record_is_an_unknown_subscription(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "on")
    async with sqlite_db() as s:
        row = await s.get(RoomLeaseInstanceRow, ex.holder.instance_id)
        record = row.client_info[ACCOUNT_KEY]
        row.client_info = {**row.client_info, ACCOUNT_KEY: {
            **record, "account": {**record["account"], "added_later": 1}}}
        await s.commit()
    assert (await _read(sqlite_db))[PRINCIPAL].last_account is None


async def test_a_client_cannot_write_it_and_a_new_registration_starts_without(
        sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "on")
    record = (await _info(sqlite_db, ex))[ACCOUNT_KEY]
    await register_instance(principal=PRINCIPAL, client_info={ACCOUNT_KEY: record})
    assert await _read(sqlite_db) == {}


async def _change(db, ex: BrokerExecutor, **values) -> None:
    async with db() as s:
        row = await s.get(RoomLeaseInstanceRow, ex.holder.instance_id)
        for name, value in values.items():
            setattr(row, name, value)
        await s.commit()


async def test_a_new_epoch_or_an_archive_mark_makes_the_answer_unknown(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "on")
    row = await _row(sqlite_db, RoomLeaseInstanceRow, ex.holder.instance_id)
    await _change(sqlite_db, ex, epoch=row.epoch + 1)
    assert await _read(sqlite_db) == {}
    await _change(sqlite_db, ex, epoch=row.epoch)
    assert PRINCIPAL in await _read(sqlite_db)
    await _change(sqlite_db, ex, client_info={
        **row.client_info, ARCHIVED_KEY: {"at": row.last_seen_at.isoformat(), "reason": "test"}})
    assert await _read(sqlite_db) == {}


async def test_two_registrations_of_one_moment_are_unknown(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.account = _account()
    ex = await _started(broker, "on")
    row = await _row(sqlite_db, RoomLeaseInstanceRow, ex.holder.instance_id)
    async with sqlite_db() as s:
        s.add(RoomLeaseInstanceRow(
            instance_id="li_twin", principal=PRINCIPAL, epoch=row.epoch, secret_sha256="0" * 64,
            client_info=row.client_info, created_at=row.created_at, last_seen_at=row.last_seen_at))
        await s.commit()
    assert await _read(sqlite_db) == {}
