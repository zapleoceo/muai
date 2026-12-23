"""Миграция 067 и замороженная DDL контракта E0 на живом Postgres.

067 накатывается на состояние после 066 (без holder_instance и room_lease_instances)
дважды и не трогает существующие строки; DDL контракта (infra/sql) применяется поверх и
держит инвариант «один принятый офер на задачу и эпоху офера».
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
INFRA = Path(__file__).resolve().parents[2] / "infra"
MIGRATION = INFRA / "migrations" / "067_room_lease_instances.sql"
CONTRACT = INFRA / "sql" / "office_v2_e0_contract.sql"
CONTRACT_TABLES = ("office_executors", "office_executor_events", "office_task_dispatch",
                   "office_offers", "office_probes",
                   "office_routing_rules", "office_task_pins", "office_triage_results",
                   "office_guards", "office_guard_hits", "agent_defs", "agent_connectors",
                   "agent_assignments")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


def _statements(path: Path) -> list[str]:
    body = "\n".join(ln.split("--", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))
    return [s.strip() for s in body.split(";")
            if s.strip() and s.strip().upper() not in ("BEGIN", "COMMIT")]


async def _run(conn, path: Path) -> None:
    for stmt in _statements(path):
        await conn.execute(sa_text(stmt))


@pytest_asyncio.fixture
async def engine(pg_schema_reset):
    from sqlalchemy.ext.asyncio import create_async_engine
    eng = create_async_engine(TEST_DB_URL)
    async with eng.begin() as conn:
        await pg_schema_reset(conn)
        for table in reversed(CONTRACT_TABLES):
            await conn.execute(sa_text(f"DROP TABLE IF EXISTS {table} CASCADE"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        await conn.execute(sa_text("DROP TABLE room_lease_instances"))
        await conn.execute(sa_text("ALTER TABLE room_tasks DROP COLUMN holder_instance, "
                                   "DROP COLUMN holder_epoch"))
        await conn.execute(sa_text(
            "INSERT INTO room_tasks (room, task_id, created_by, status, fencing_token, paths, "
            "priority, refs, depends_on, auto_pickup, lease_holder) VALUES ('main', 'old', "
            "'claude', 'in_progress', 7, '[]', 2, '[]', '[]', false, 'claude')"))
    yield eng
    async with eng.begin() as conn:
        for table in reversed(CONTRACT_TABLES):
            await conn.execute(sa_text(f"DROP TABLE IF EXISTS {table} CASCADE"))
    await eng.dispose()


async def test_migration_067_is_additive_and_idempotent(engine):
    for _ in range(2):
        async with engine.begin() as conn:
            await _run(conn, MIGRATION)
    async with engine.begin() as conn:
        row = (await conn.execute(sa_text(
            "SELECT fencing_token, lease_holder, holder_instance, holder_epoch "
            "FROM room_tasks WHERE task_id = 'old'"))).one()
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations WHERE version = "
            "'067_room_lease_instances'"))).scalar_one()
    assert tuple(row) == (7, "claude", None, None)
    assert applied == 1


async def test_contract_ddl_applies_and_keeps_one_accepted_offer(engine):
    async with engine.begin() as conn:
        await _run(conn, MIGRATION)
        await _run(conn, CONTRACT)
        await _run(conn, CONTRACT)
        present = set((await conn.execute(sa_text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))).scalars())
        assert set(CONTRACT_TABLES) <= present
        await conn.execute(sa_text(
            "INSERT INTO room_lease_instances (instance_id, principal, secret_sha256) "
            "VALUES ('li_a', 'claude', 'x'), ('li_b', 'claude', 'y')"))
        await conn.execute(sa_text(
            "INSERT INTO office_executors (executor_id, principal, runtime, machine) "
            "VALUES ('li_a', 'claude', 'claude-code', 'acer'), "
            "('li_b', 'claude', 'claude-code', 'asus')"))
        offer = ("INSERT INTO office_offers (offer_id, room, task_id, executor_id, round, "
                 "offer_epoch, state, accepted_fencing, expires_at) VALUES (:id, 'main', "
                 "'old', :ex, 1, 1, 'accepted', 8, now())")
        await conn.execute(sa_text(offer), {"id": "o1", "ex": "li_a"})
    triage = ("INSERT INTO office_triage_results (room, task_id, offer_epoch, reason, source) "
              "VALUES ('main', 'old', :e, 'r', 'rules')")
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(sa_text(offer), {"id": "o2", "ex": "li_b"})
    async with engine.begin() as conn:
        await conn.execute(sa_text(triage), {"e": 1})
    with pytest.raises(IntegrityError):  # один совет триажа на эпоху оферов
        async with engine.begin() as conn:
            await conn.execute(sa_text(triage), {"e": 1})
    with pytest.raises(IntegrityError):  # принятый офер без аренды не бывает
        async with engine.begin() as conn:
            await conn.execute(sa_text(
                "INSERT INTO office_offers (offer_id, room, task_id, executor_id, round, "
                "offer_epoch, state, expires_at) VALUES ('o3', 'main', 'old', 'li_b', 1, 2, "
                "'accepted', now())"))
