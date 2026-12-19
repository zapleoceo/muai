"""PostgreSQL: миграция 108 (журнал Финансиста) идемпотентна; откат без потери строк — пустую таблицу
удаляет, с данными переносит целиком в отдельную схему и снимает запись учёта."""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"


def _sql(path: Path, schema: str) -> str:
    text = "\n".join(line for line in path.read_text(encoding="utf8").splitlines() if not line.startswith("\\"))
    return text.replace("rollback_108", f"{schema}_rb").replace("public.", f"{schema}.")


def _url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    return url.replace("postgresql+asyncpg:", "postgresql:")


@pytest_asyncio.fixture
async def db() -> AsyncIterator[tuple[asyncpg.Connection, str]]:
    conn = await asyncpg.connect(_url())
    schema = f"fin108_{uuid.uuid4().hex[:8]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
        await conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text)")
        yield conn, schema
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP SCHEMA IF EXISTS {schema}_rb CASCADE")
        await conn.close()


async def _apply(conn: asyncpg.Connection, schema: str) -> None:
    await conn.execute(_sql(MIGRATIONS / "108_financier_runs.sql", schema))
    await conn.execute("INSERT INTO schema_migrations VALUES ('108_financier_runs', 't') ON CONFLICT DO NOTHING")


async def _exists(conn: asyncpg.Connection, name: str) -> bool:
    return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)


@pytest.mark.asyncio
async def test_108_idempotent_and_rollback_keeps_rows(db):
    conn, schema = db
    await _apply(conn, schema)
    await _apply(conn, schema)
    await conn.execute("INSERT INTO financier_runs (kind, started_at, finished_at, status, summary)"
                       " VALUES ('nightly', now(), now(), 'ok', '{\"linked\": 3}')")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("INSERT INTO financier_runs (kind, started_at, finished_at, status)"
                           " VALUES ('hourly', now(), now(), 'ok')")
    await conn.execute(_sql(MIGRATIONS / "rollback/108_financier_runs.down.sql", schema))
    assert not await _exists(conn, f"{schema}.financier_runs")
    assert await conn.fetchval(f"SELECT summary->>'linked' FROM {schema}_rb.financier_runs") == "3"
    assert await conn.fetchval("SELECT count(*) FROM schema_migrations") == 0


@pytest.mark.asyncio
async def test_108_rollback_drops_empty_table(db):
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(_sql(MIGRATIONS / "rollback/108_financier_runs.down.sql", schema))
    assert not await _exists(conn, f"{schema}.financier_runs")
    assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = $1)", f"{schema}_rb")
