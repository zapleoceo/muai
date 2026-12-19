"""PostgreSQL: миграция 108 (таблицы Финансиста) идемпотентна и накатывается снова после отката; откат без
потери строк — пустые таблицы удаляет, с данными переносит целиком в отдельную схему; частичные индексы
не дают одной операции закрыть два платежа, а одному чеку — две операции."""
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
    for table in ("financier_runs", "financier_suggestions", "financier_seen"):
        assert not await _exists(conn, f"{schema}.{table}")
    assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = $1)", f"{schema}_rb")
    await _apply(conn, schema)  # снова после отката
    assert await _exists(conn, f"{schema}.financier_suggestions")


SUGGEST = ("INSERT INTO financier_suggestions (kind, key, tx_id, target_id, created_at) VALUES ($1, $2, $3, $4, now())"
           " ON CONFLICT DO NOTHING")


@pytest.mark.asyncio
async def test_108_suggestion_guards(db):
    conn, schema = db
    await _apply(conn, schema)
    assert await conn.execute(SUGGEST, "plan_paid", "1:31", 1, 31) == "INSERT 0 1"
    assert await conn.execute(SUGGEST, "plan_paid", "1:32", 1, 32) == "INSERT 0 0"  # операция — один платёж
    assert await conn.execute(SUGGEST, "plan_paid", "2:31", 2, 31) == "INSERT 0 0"  # платёж — одна операция
    assert await conn.execute(SUGGEST, "event_link", "1:77", 1, 77) == "INSERT 0 1"
    assert await conn.execute(SUGGEST, "event_link", "2:77", 2, 77) == "INSERT 0 0"  # чек — одна операция
    await conn.execute("UPDATE financier_suggestions SET status = 'rejected' WHERE key = '1:31'")
    assert await conn.execute(SUGGEST, "plan_paid", "1:31", 1, 31) == "INSERT 0 0"  # отказ помнится
    assert await conn.execute(SUGGEST, "plan_paid", "1:32", 1, 32) == "INSERT 0 1"
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(SUGGEST, "mark_paid", "x", 1, 1)
