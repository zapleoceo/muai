"""Интеграционное дерево Офиса на живом Postgres (Dot): потеря аренды исполнителем брокера
без второй работы. Прогон №1 поставлен, аренда истекла (часы аренды сдвинуты в прошлое),
задачу берёт другой экземпляр с бо́льшим fencing; старый держатель со старым fencing
получает отказ, второй прогон не ставится. Только синтетика: брокер — фейк."""
from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_broker_fake import FakeBroker
from office_e4_synthetic import SyntheticAccess, open_task, router, set_policy

BROKER = "broker-claude"
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{BROKER}:primary,claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{BROKER}=claude@acc-main")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _taken_over(db):
    """Брокер принял задачу и поставил прогон №1; аренда истекла; claude взял задачу."""
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_config import parse_workers
    from vera_shared.office.executors.broker_runs import report
    from vera_shared.room import tasks
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.room.task_errors import StaleLease
    from vera_shared.timeutil import utc_naive_now

    broker = FakeBroker()
    (worker,) = parse_workers(f"{BROKER}=claude@acc-main")
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess())
    await ex.register()
    await ex.tick()
    await set_policy(db, [BROKER, "claude"])
    await open_task(db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    assert [r.idempotency_key for r in broker.submitted] == ["office:main:t1:1"]
    run = ex.runs[("main", "t1")]
    async with db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.lease_until = utc_naive_now() - timedelta(seconds=1)
        await s.commit()
    with pytest.raises(StaleLease):
        await report(ex.holder, run, "broker: после потери аренды")
    # офер этой эпохи уже accepted: диспетчер E4 задачу заново не предлагает
    assert await live.offer_due(router(), "main", "t1") == 0
    claude = (await register_instance(principal="claude"))["instance"]
    await tasks.claim(room="main", task_id="t1", agent="claude", lease_seconds=600,
                      instance=claude)
    return ex, broker, run, claude


async def test_stale_holder_is_fenced_off_and_no_second_run_starts(pg_db):
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.executors.broker_runs import release_run, report
    from vera_shared.room.task_errors import StaleLease

    ex, broker, run, claude = await _taken_over(pg_db)
    with pytest.raises(StaleLease):
        await report(ex.holder, run, "broker: старый fencing")
    with pytest.raises(StaleLease):
        await release_run(ex.holder, run, "blocked", "checkpoint: старый fencing")
    broker.emit(run.run_id, "tool.call", name="Edit")
    broker.emit(run.run_id, "run.completed", final_text="готово")
    await ex.tick()  # pump: запись со старым fencing → StaleLease → отмена прогона №1
    assert broker.cancelled == [run.run_id] and ex.runs == {}
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        ours = (await s.execute(select(RoomTaskEventRow.kind, RoomTaskEventRow.fencing_token)
                                .where(RoomTaskEventRow.task_id == "t1",
                                       RoomTaskEventRow.agent == BROKER))).all()
    assert (task.lease_holder, task.holder_instance, task.fencing_token, task.status) == (
        "claude", claude.split("~")[0], 2, "in_progress")
    # от брокера в журнале только работа под fencing 1: захват и постановка прогона №1
    assert {f for _, f in ours} == {1} and [k for k, _ in ours].count("progress") == 1
    await ex.tick()
    assert len(broker.submitted) == 1


@pytest.mark.xfail(strict=True, reason=(
    "finding: pump_run checks the lease only when it writes (progress, terminal, extension "
    "every 300 s); a quiet broker run #1 keeps running next to the new holder until it "
    "emits a reportable event"))
async def test_quiet_run_is_cancelled_once_the_lease_is_lost(pg_db):
    ex, broker, run, _ = await _taken_over(pg_db)
    await ex.tick()
    assert broker.cancelled == [run.run_id] and ex.runs == {}
    assert len(broker.submitted) == 1
