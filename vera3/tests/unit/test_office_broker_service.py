"""Synthetic broker only. No credentials, requests or production database."""
import asyncio
from contextlib import nullcontext
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_broker as service
from sqlalchemy import select
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    _offered,
    _ready,
    _row,
    env,
)
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_port import BrokerRefused

pytestmark = pytest.mark.asyncio


@pytest.fixture
def enabled(env, monkeypatch):  # noqa: F811
    from vera_shared.office.executors import broker_stop

    monkeypatch.setattr(broker_stop, "STOP_WAIT_S", 0)
    monkeypatch.setenv("OFFICE_DISPATCH", "shadow")
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setenv("OFFICE_BROKER_PROJECT_ACCESS", "attested")
    monkeypatch.setenv("OFFICE_BROKER_URL", "https://broker.invalid")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTOR_KEY", "synthetic-test")
    monkeypatch.delenv("BROKER_PROJECT_KEY", raising=False)


@pytest.mark.parametrize(("key", "value"), [
    ("OFFICE_BROKER_EXECUTORS", ""), ("OFFICE_BROKER_EXECUTORS", "invalid"),
    ("OFFICE_BROKER_PROJECT_ACCESS", ""), ("OFFICE_DISPATCH", "old"),
    ("OFFICE_DISPATCH_CANARY", ""), ("OFFICE_DISPATCH_CANARY", "family"),
    ("OFFICE_EXECUTOR_TIERS", ""), ("OFFICE_BROKER_EXECUTOR_KEY", ""),
    ("OFFICE_BROKER_URL", "http://broker.invalid"), ("BROKER_PROJECT_KEY", "synthetic-test"),
])
async def test_disabled(enabled, monkeypatch, key, value):
    assert service.configured()
    monkeypatch.setenv(key, value)
    assert not service.configured()


async def test_worker_without_a_model_is_reported_at_start(enabled, monkeypatch, caplog):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{PRINCIPAL}=claude@acc-main")
    assert not service.configured()
    assert "will not start" in caplog.text and "the model is required" in caplog.text


async def test_election_and_no_grants(sqlite_db, enabled, monkeypatch):
    from office_e4_synthetic import set_policy

    assert not await service._authorized()
    await set_policy(sqlite_db, [PRINCIPAL])
    assert await service._authorized()
    connection = AsyncMock()
    connection.scalar.return_value = False
    monkeypatch.setattr(service, "BrokerExecutors", lambda factory: pytest.fail("second leader"))
    await service._serve(connection)


async def test_leader_shutdown(sqlite_db, enabled, monkeypatch):
    from office_e4_synthetic import set_policy

    await set_policy(sqlite_db, [PRINCIPAL])
    connection = AsyncMock()
    connection.invalidated = False
    runner = AsyncMock()
    runner.tick.side_effect = asyncio.CancelledError
    monkeypatch.setattr(service, "BrokerExecutors", lambda factory: runner)
    with pytest.raises(asyncio.CancelledError):
        await service._serve(connection)
    runner.tick.assert_awaited_once()
    runner.stop.assert_awaited_once()


@pytest.mark.parametrize("mode", ["submit", "cancel", "quota"])
async def test_no_second_run_if_outcome_unknown(sqlite_db, enabled, mode):
    from office_broker_fake import FakeBroker

    broker = FakeBroker()
    if mode == "submit":
        broker.refuse_submit = "unavailable"
    broker.cancel = AsyncMock(side_effect=BrokerRefused("unavailable"))
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    if mode == "quota":
        broker.emit(101, "run.waiting_quota", not_before="2026-12-13T10:00:00", attempt=1)
        await ex.tick()
    await ex.stop()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder) == ("in_progress", PRINCIPAL)
    assert len(broker.submitted) == int(mode != "submit")


@pytest.mark.parametrize("error", [TimeoutError, asyncio.CancelledError])
async def test_interrupted_submit_leaves_the_card_to_the_next_loop(sqlite_db, enabled, error):
    from office_broker_fake import FakeBroker

    broker = FakeBroker()
    broker.submit = AsyncMock(side_effect=error)
    executor = await _ready(sqlite_db, broker)
    with pytest.raises(error) if error is asyncio.CancelledError else nullcontext():
        await _offered(sqlite_db, executor)
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder) == ("in_progress", PRINCIPAL)
    broker.submit.assert_awaited_once()
    await executor.stop()


async def test_runner_isolates_errors_and_stops_every_worker_on_cancel(monkeypatch, caplog):
    from vera_shared.office.executors import broker_runner

    runner = broker_runner.BrokerExecutors(AsyncMock())
    broken, healthy = AsyncMock(), AsyncMock()
    broken.tick.side_effect = [TimeoutError("sensitive"), asyncio.CancelledError()]
    broken.stop.side_effect = RuntimeError("sensitive")
    runner.executors = {"broken": broken, "healthy": healthy}
    monkeypatch.setattr(runner, "reconcile", AsyncMock(return_value=runner.executors))
    monkeypatch.setattr(broker_runner, "TICK_S", 0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner.run_forever(), timeout=3)
    healthy.tick.assert_awaited_once()
    healthy.stop.assert_awaited_once()
    broken.stop.assert_awaited_once()
    assert not runner.executors
    assert "tick failed" in caplog.text and "stop failed" in caplog.text
    assert "sensitive" not in caplog.text


async def test_one_broker_run_and_clean_shutdown(sqlite_db, enabled, monkeypatch):
    from office_broker_fake import FakeBroker
    from office_e4_synthetic import SyntheticAccess, open_task, router, set_policy
    from vera_shared.office.dispatch import live
    from vera_shared.office.executors.broker_runner import BrokerExecutors

    broker = FakeBroker()
    await set_policy(sqlite_db, [PRINCIPAL])
    await open_task(sqlite_db, "t1")
    connection = AsyncMock()
    connection.invalidated = False
    runner = BrokerExecutors(lambda: broker, access=SyntheticAccess())
    monkeypatch.setattr(service, "BrokerExecutors", lambda factory: runner)
    steps = 0

    async def after_tick():
        nonlocal steps
        await runner_tick()
        steps += 1
        if steps == 1:
            assert await live.offer_due(router(), "main", "t1") == 1
        if steps == 3:
            connection.invalidated = True

    runner_tick = runner.tick
    monkeypatch.setattr(runner, "tick", after_tick)
    monkeypatch.setattr(service, "TICK_S", 0)
    await service._serve(connection)
    assert len(broker.submitted) == 1 and broker.cancelled == []
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder) == ("in_progress", PRINCIPAL)
    async with sqlite_db() as s:
        (offer,) = await s.scalars(select(OfficeOfferRow))
    assert offer.reason is None  # прогон идёт у Брокера, его подхватит следующий цикл
    assert runner.executors == {}
