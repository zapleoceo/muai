"""PostgreSQL: миграция 148 и гонка двух циклов бота за один идущий прогон."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from test_finance_tables_pg import _sql, _test_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_broker_fake import FakeBroker  # noqa: E402
from office_e4_synthetic import (  # noqa: E402
    SyntheticAccess,
    open_task,
    router,
    set_policy,
)

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
UP, DOWN = "148_broker_runs.sql", "rollback/148_broker_runs.down.sql"
BROKER = "broker-claude"


@pytest_asyncio.fixture
async def migrated(monkeypatch, pg_schema_reset):
    """Таблицы создаёт миграция, а не модель: код обязан работать именно с ними."""
    from vera_shared.db.engine import close_engine, get_session, init_engine

    monkeypatch.setenv("DATABASE_URL", _test_url())
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{BROKER}:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    await close_engine()
    engine = await init_engine(_test_url())
    conn = await asyncpg.connect(_test_url().replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS office_broker_runs, office_broker_pauses")
        await conn.execute(_sql(UP))
        yield conn, get_session
    finally:
        await conn.close()
        await close_engine()


def _executor(broker: FakeBroker):
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_config import parse_workers

    (worker,) = parse_workers(f"{BROKER}=claude:claude-sonnet-5-5@acc-main")
    return BrokerExecutor(worker, broker, access=SyntheticAccess())


async def _running(db):
    from vera_shared.office.dispatch import live

    broker = FakeBroker()
    ex = _executor(broker)
    await set_policy(db, [BROKER])
    await ex.register()
    await ex.tick()
    await open_task(db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    assert ex.runs[("main", "t1")].run_id == 101
    return ex, broker


async def test_the_migration_goes_up_twice_and_down(migrated) -> None:
    conn, _ = migrated
    await conn.execute(_sql(UP))
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
    await conn.execute(_sql(DOWN))
    for table in ("office_broker_runs", "office_broker_pauses"):
        assert await conn.fetchval("SELECT to_regclass($1)", table) is None
    await conn.execute(_sql(UP))
    assert await conn.fetchval("SELECT count(*) FROM office_broker_runs") == 0


async def test_two_loops_race_for_one_run(migrated) -> None:
    from vera_shared.db.models_room import RoomTaskEventRow
    from vera_shared.office.executors.broker_run_store import left_runs, take_over

    _, db = migrated
    ex, broker = await _running(db)
    await ex.stop()
    loops = [_executor(broker) for _ in range(2)]
    for loop in loops:
        await loop.register()
    ((key, previous),) = await left_runs(BROKER, loops[0].holder.instance_id)
    taken = await asyncio.gather(*(take_over(loop.holder, key, previous) for loop in loops))
    assert sorted(run is None for run in taken) == [False, True]
    (winner,) = (run for run in taken if run is not None)
    assert winner.run_id == 101 and len(broker.submitted) == 1
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "rebind")) == 1


async def test_a_run_cut_by_a_broker_restart_goes_on(migrated) -> None:
    _, db = migrated
    ex, broker = await _running(db)
    broker.emit(101, "session.assigned", session_id="1a6d5af1-e873-4594-95d7-ba705738d4c8")
    broker.emit(101, "run.failed", error_class="worker_lost", message="m")
    await ex.pump()
    await ex.pump()
    assert len(broker.submitted) == 2 and ex.runs[("main", "t1")].run_id == 102
    assert broker.submitted[1].session_id == "1a6d5af1-e873-4594-95d7-ba705738d4c8"


async def test_a_card_has_one_unfinished_run(migrated) -> None:
    from vera_shared.db.models_office_broker_runs import OfficeBrokerRunRow

    _, db = migrated
    await _running(db)
    now = datetime(2026, 12, 26)
    async with db() as s:
        s.add(OfficeBrokerRunRow(key="other", room="main", task_id="t1", principal=BROKER,
                                 holder_instance="i", fencing=2, state="submitting", context={},
                                 started_at=now, updated_at=now))
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()


async def test_an_ended_run_keeps_no_card_text(migrated) -> None:
    conn, db = migrated
    ex, broker = await _running(db)
    broker.emit(101, "run.completed", final_text="done")
    await ex.pump()
    row = await conn.fetchrow("SELECT state, request, context::text AS context FROM office_broker_runs")
    assert tuple(row) == ("settled", None, "{}")


async def test_a_cancelled_card_closes_its_run(migrated) -> None:
    from vera_shared.office.executors.broker_run_store import erase_ended

    conn, db = migrated
    await _running(db)
    await conn.execute("UPDATE room_tasks SET status = 'cancelled', lease_holder = NULL, lease_until = NULL")
    await erase_ended()
    row = await conn.fetchrow("SELECT state, request, context::text AS context FROM office_broker_runs")
    assert tuple(row) == ("card_closed", None, "{}")


async def _next_loop(broker: FakeBroker):
    ex = _executor(broker)
    await ex.register()
    await ex.tick()
    return ex


async def test_the_next_loop_leads_the_live_run_not_the_ended_one(migrated) -> None:
    """Под одной арендой две строки: законченный прогон 101 и идущий 102."""
    conn, db = migrated
    ex, broker = await _running(db)
    await ex.stop()
    await conn.execute("""
        INSERT INTO office_broker_runs (key, room, task_id, principal, holder_instance, fencing, run_id, state,
                                        context, started_at, updated_at, finished_at)
        SELECT 'ended', room, task_id, principal, holder_instance, fencing, 100, 'settled',
               context, started_at - interval '1 minute', updated_at, updated_at FROM office_broker_runs""")
    ex = await _next_loop(broker)
    assert ex.runs[("main", "t1")].run_id == 101 and broker.cancelled == []


async def test_only_a_later_lease_is_another_loop(migrated) -> None:
    from vera_shared.office.executors.broker_run_store import save_check
    from vera_shared.room.task_errors import StaleLease

    conn, db = migrated
    ex, _ = await _running(db)
    run = ex.runs[("main", "t1")]
    await conn.execute("UPDATE office_broker_runs SET holder_instance = 'other', fencing = $1", run.fencing - 1)
    await save_check(ex.holder, run, "submit: unavailable")
    await conn.execute("UPDATE office_broker_runs SET fencing = $1", run.fencing + 1)
    with pytest.raises(StaleLease):
        await save_check(ex.holder, run, "submit: unavailable")


@pytest.mark.parametrize("broken", ["context = '[1]'", "context = 'null'", "context = '{\"card\": 1}'",
                                    "request = '{\"unknown\": 1}'"])
async def test_an_unreadable_row_returns_its_card(migrated, broken) -> None:
    conn, db = migrated
    ex, broker = await _running(db)
    await ex.stop()
    await conn.execute(f"UPDATE office_broker_runs SET {broken}")
    ex = await _next_loop(broker)
    row = await conn.fetchrow("SELECT state, request, context::text AS context, finished_at IS NOT NULL AS ended "
                              "FROM office_broker_runs")
    assert tuple(row) == ("unreadable", None, "{}", True) and ex.runs == {} and broker.cancelled == []
    task = await conn.fetchrow("SELECT status, note FROM room_tasks")
    assert task["status"] == "open" and "broker run 101 is not readable" in task["note"]


async def test_a_card_cancelled_between_two_loops_stops_its_run(migrated) -> None:
    from vera_shared.room.owner_task_actions import cancel_by_owner

    conn, db = migrated
    ex, broker = await _running(db)
    await ex.stop()
    await cancel_by_owner(room="main", task_id="t1", reason="не нужно")
    await _next_loop(broker)
    assert broker.cancelled == [101]
    assert await conn.fetchval("SELECT state FROM office_broker_runs") == "cancel_sent"


async def test_pauses_are_kept(migrated) -> None:
    from vera_shared.office.executors.broker_run_store import load_pauses, save_pauses

    until = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    for pauses in ({"*": (until, 2), "office": (until, 1)}, {"*": (until, 3)}):
        await save_pauses(BROKER, "acc-main", pauses)
        assert await load_pauses(BROKER, "acc-main") == pauses
