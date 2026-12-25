"""Миграция 141 на живом Postgres: индексы те же, что в ORM; на реестре с тысячами старых
записей планировщик берёт их для подбора (pick_executors, proven_results); откат снимает."""
from __future__ import annotations

import os
import re
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from vera_shared.db.models_office_access import OfficeAccessResultRow
from vera_shared.db.models_office_registry import OfficeExecutorRow

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = URL.replace("+asyncpg", "")
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra" / "migrations"
UP = MIGRATIONS / "141_office_registry_live_indexes.sql"
DOWN = MIGRATIONS / "rollback" / "141_office_registry_live_indexes.down.sql"
TABLES = {"ix_office_executors_ready_until": "office_executors",
          "ix_office_access_results_live": "office_access_results"}
OLD, LIVE = 5000, 10
NOW = "(now() AT TIME ZONE 'utc')"
# Условия те же, что отправляют pick_executors и proven_results.
QUERIES = {
    "ix_office_executors_ready_until": (
        f"SELECT executor_id FROM office_executors WHERE ready_until > {NOW}", ()),
    "ix_office_access_results_live": (
        f"SELECT instance_id FROM office_access_results WHERE room = $1 AND expires_at > {NOW}",
        ("main",)),
}

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


async def test_orm_declares_the_141_indexes():
    names = {i.name for i in OfficeExecutorRow.__table__.indexes}
    names |= {i.name for i in OfficeAccessResultRow.__table__.indexes}
    assert set(TABLES) <= names


@pytest_asyncio.fixture
async def conn(pg_schema_reset):
    engine = create_async_engine(URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
    await engine.dispose()
    db = await asyncpg.connect(DSN)
    await db.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version text PRIMARY KEY, applied_at timestamptz DEFAULT now(), note text)")
    yield db
    await db.close()


async def _run(db: asyncpg.Connection, path: Path) -> None:
    """По одной команде: CONCURRENTLY не идёт в общей транзакции."""
    sql = re.sub(r"^(--|\\).*$", "", path.read_text(encoding="utf-8"), flags=re.M)
    for statement in filter(None, (part.strip() for part in sql.split(";"))):
        await db.execute(statement)


async def _indexes(db: asyncpg.Connection) -> dict[str, str]:
    rows = await db.fetch("SELECT indexname, indexdef FROM pg_indexes "
                          "WHERE tablename = ANY($1::text[])", sorted(set(TABLES.values())))
    return {r["indexname"]: r["indexdef"] for r in rows if r["indexname"] in TABLES}


async def test_141_matches_orm_and_rolls_back(conn):
    orm = await _indexes(conn)
    assert set(orm) == set(TABLES) == set(QUERIES)
    await _run(conn, DOWN)
    assert await _indexes(conn) == {}
    await _run(conn, UP)
    await _run(conn, UP)  # повторный накат ничего не меняет
    assert await _indexes(conn) == orm


async def _old_registry(db: asyncpg.Connection) -> None:
    """OLD экземпляров с истёкшей готовностью и результатами; LIVE живых. Ничего не удаляем."""
    total = OLD + LIVE
    await db.execute(f"""
        INSERT INTO room_lease_instances (instance_id, principal, epoch, secret_sha256, client_info)
        SELECT 'li_' || g, 'claude', 1, repeat('0', 64), '{{}}' FROM generate_series(1, {total}) g""")
    await db.execute(f"""
        INSERT INTO office_executors (executor_id, principal, runtime, machine, status, epoch,
                                      projects_available, max_parallel, capabilities, tier,
                                      quota_state, ready_until)
        SELECT 'li_' || g, 'claude', 'claude-code', 'acer',
               CASE WHEN g > {OLD} THEN 'ready' ELSE 'offline' END, 1, '[]', 1, '[]', 'probe', 'ok',
               {NOW} + CASE WHEN g > {OLD} THEN interval '5 minutes' ELSE -interval '30 days' END
        FROM generate_series(1, {total}) g""")
    await db.execute(f"""
        INSERT INTO office_access_results (room, project_key, repo, principal, workspace_id,
                                           instance_id, epoch, grant_version, nonce_sha256,
                                           verified_at, expires_at, evidence)
        SELECT 'main', 'vera', 'zapleoceo/muai', 'claude', 'ws-acer', 'li_' || g, 1, 1,
               repeat('0', 64), {NOW} - interval '31 days',
               {NOW} + CASE WHEN g > {OLD} THEN interval '30 minutes' ELSE -interval '30 days' END,
               '{{}}'
        FROM generate_series(1, {total}) g""")
    await db.execute("ANALYZE office_executors")
    await db.execute("ANALYZE office_access_results")


async def test_141_indexes_fit_the_pick_queries(conn):
    await _old_registry(conn)
    for name, (sql, args) in QUERIES.items():
        plan = "\n".join(r[0] for r in await conn.fetch(f"EXPLAIN {sql}", *args))
        assert name in plan, plan
        assert len(await conn.fetch(sql, *args)) == LIVE


async def test_without_141_the_same_queries_read_the_whole_registry(conn):
    """«До»: без индексов те же условия читают весь реестр, OLD + LIVE строк на LIVE ответов."""
    await _old_registry(conn)
    await _run(conn, DOWN)
    for name, (sql, args) in QUERIES.items():
        plan = "\n".join(r[0] for r in await conn.fetch(f"EXPLAIN {sql}", *args))
        assert name not in plan, plan
