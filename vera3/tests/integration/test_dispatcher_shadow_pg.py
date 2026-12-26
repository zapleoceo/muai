"""Миграция 105 на живом Postgres: накат и откат таблицы dispatcher_shadow, которую больше никто не пишет."""
from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
INFRA = Path(__file__).resolve().parents[2] / "infra"
UP = INFRA / "migrations" / "105_dispatcher_shadow.sql"
DOWN = INFRA / "rollback" / "105_dispatcher_shadow_down.sql"
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


def _sql(path: Path) -> str:
    # psql-команды (\set) asyncpg не понимает; остальное — тот же файл, что катится на прод.
    return "\n".join(ln for ln in path.read_text(encoding="utf-8").splitlines()
                     if not ln.startswith("\\"))


@pytest_asyncio.fixture
async def pg_conn():
    conn = await asyncpg.connect(TEST_DB_URL.replace("postgresql+asyncpg:", "postgresql:"))
    yield conn
    await conn.close()


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset, pg_conn):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models_inbox  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    await pg_conn.execute(
        "DROP TABLE IF EXISTS dispatcher_shadow; DROP TABLE IF EXISTS dispatcher_shadow_105_saved;"
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now());"
        "DELETE FROM schema_migrations WHERE version = '105_dispatcher_shadow'")
    for _ in range(2):
        await pg_conn.execute(_sql(UP))
    yield get_session
    await close_engine()


async def _shadow_row(conn: asyncpg.Connection, item_id: int, table: str = "dispatcher_shadow") -> None:
    await conn.execute(
        f"INSERT INTO {table} (item_id, source_kind, source_ref, received_at, decided_at,"
        " decision_ms, sla_state, reaction, decided_by)"
        " VALUES ($1, 'event', $2, now(), now(), 10, 'in_time', 'no_action', 'rule:x')",
        item_id, str(item_id))


async def test_migration_105_is_idempotent_and_checks_sla_state(pg_db):
    async with pg_db() as s:
        assert (await s.execute(sa_text(
            "SELECT count(*) FROM schema_migrations WHERE version = '105_dispatcher_shadow'"
        ))).scalar_one() == 1
        with pytest.raises(IntegrityError, match="ck_dispatcher_shadow_sla"):
            await s.execute(sa_text(
                "INSERT INTO dispatcher_shadow (item_id, source_kind, source_ref, received_at,"
                " decided_at, decision_ms, sla_state, reaction, decided_by)"
                " VALUES (1, 'event', '1', now(), now(), 1, 'fast', 'spam', 'rule:x')"))


async def test_migration_105_up_down_up_keeps_rows(pg_db, pg_conn):
    await _shadow_row(pg_conn, 1)
    await pg_conn.execute(_sql(DOWN))
    assert await pg_conn.fetchval("SELECT to_regclass('public.dispatcher_shadow')") is None
    assert await pg_conn.fetchval("SELECT count(*) FROM dispatcher_shadow_105_saved") == 1
    indexes = {r["indexname"] for r in await pg_conn.fetch(
        "SELECT indexname FROM pg_indexes WHERE tablename = 'dispatcher_shadow_105_saved'")}
    assert indexes == {"dispatcher_shadow_105_saved_pkey", "ix_dispatcher_shadow_105_saved_decided"}
    assert await pg_conn.fetchval(
        "SELECT count(*) FROM schema_migrations WHERE version = '105_dispatcher_shadow'") == 0
    await pg_conn.execute(_sql(DOWN))  # повтор отката безопасен
    await pg_conn.execute(_sql(UP))  # повторный накат чистый: имена ключа и индекса свободны
    assert await pg_conn.fetchval(
        "SELECT count(*) FROM schema_migrations WHERE version = '105_dispatcher_shadow'") == 1
    assert await pg_conn.fetchval("SELECT count(*) FROM dispatcher_shadow") == 0
    await _shadow_row(pg_conn, 1)
    await _shadow_row(pg_conn, 2)
    await pg_conn.execute(_sql(DOWN))  # второй откат дописывает остаток, первая запись не дублируется
    assert await pg_conn.fetchval("SELECT count(*) FROM dispatcher_shadow_105_saved") == 2
    assert await pg_conn.fetchval("SELECT to_regclass('public.dispatcher_shadow')") is None
    await pg_conn.execute(_sql(UP))
