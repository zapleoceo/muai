"""PostgreSQL: миграция 104 (H2) — статистика источников, идемпотентный отчёт прогона,
откат без потери данных и повторное применение после отката."""
from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.hub.repo_sources import helps_with, record_source_call, report_useful

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
MIGRATION = "104_hub_source_stats.sql"
ROLLBACK = "-- Rollback: "
TABLES = ("hub_source_stats", "hub_source_reports")


def _sql(name: str) -> str:
    text = (MIGRATIONS / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


def _rollback() -> str:
    line = next(x for x in (MIGRATIONS / MIGRATION).read_text(encoding="utf8").splitlines()
                if x.startswith(ROLLBACK))
    return line[len(ROLLBACK):]


def _url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url


async def _copies(conn: asyncpg.Connection, table: str) -> list[str]:
    return [r["relname"] for r in await conn.fetch(
        "SELECT relname FROM pg_class WHERE relkind = 'r' AND relname LIKE $1 "
        "AND pg_table_is_visible(oid) ORDER BY relname", f"{table}_rb%")]


async def _drop(conn: asyncpg.Connection) -> None:
    for table in TABLES:
        for copy in await _copies(conn, table):
            await conn.execute(f'DROP TABLE IF EXISTS "{copy}" CASCADE')
        await conn.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await conn.execute("DELETE FROM schema_migrations WHERE version = '104_hub_source_stats'")


@pytest.mark.asyncio
async def test_104_counts_once_per_run_and_rolls_back_without_loss():
    url = _url()
    await close_engine()
    await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version text PRIMARY KEY, "
                           "note text, applied_at timestamp DEFAULT now())")
        await _drop(conn)
        await conn.execute(_sql(MIGRATION))
        await conn.execute(_sql(MIGRATION))

        await record_source_call("finance", "vera/finance", "остатки", 100)
        await record_source_call("finance", "vera/finance", "остатки", 300)
        marks = [("vera/finance", "остатки", True), ("personal/telegram", "остатки", False)]
        assert await report_useful("finance", "run-1", marks) == 2
        assert await report_useful("finance", "run-1", marks) == 0, "повтор прогона пуст"
        assert await report_useful("finance", "run-1", [("vera/finance", "остатки", False)]) == 0
        row = await conn.fetchrow("SELECT calls, useful, avg_ms FROM hub_source_stats "
                                  "WHERE agent='finance' AND connector='vera/finance'")
        assert dict(row) == {"calls": 2, "useful": 1, "avg_ms": 200}
        assert await helps_with("finance") == {"vera/finance": ["остатки"]}
        assert await helps_with("dispatcher") == {}

        await conn.execute(_rollback())
        [stats] = await _copies(conn, "hub_source_stats")
        [reports] = await _copies(conn, "hub_source_reports")
        assert await conn.fetchval(f'SELECT count(*) FROM "{stats}"') == 1
        assert await conn.fetchval(f'SELECT count(*) FROM "{reports}"') == 2
        await conn.execute(_sql(MIGRATION))
        assert await conn.fetchval("SELECT count(*) FROM hub_source_stats") == 0
        await report_useful("finance", "run-2", marks)
        await conn.execute(_rollback())
        assert len(await _copies(conn, "hub_source_stats")) == 2, "второй откат не теряет первый"
        assert len(await _copies(conn, "hub_source_reports")) == 2
        await conn.execute(_sql(MIGRATION))
    finally:
        await _drop(conn)
        await conn.close()
        await close_engine()
