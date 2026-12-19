"""PostgreSQL: migration 109 gives hub_upstreams a generation that changes on every enable,
disable or repoint, never repeats, leaves rows and other updates alone, and rolls back cleanly."""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
MIGRATION = "109_hub_access_generation.sql"
ROLLBACK = "-- Rollback: "


def _sql(name: str) -> str:
    text = (MIGRATIONS / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


def _rollback(name: str) -> str:
    line = next(x for x in (MIGRATIONS / name).read_text(encoding="utf8").splitlines()
                if x.startswith(ROLLBACK))
    return line[len(ROLLBACK):]


def _url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    return url.replace("postgresql+asyncpg:", "postgresql:")


@pytest_asyncio.fixture
async def hub_db() -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(_url())
    schema = f"hub109_{uuid.uuid4().hex[:8]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
        await conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text, "
                           "applied_at timestamp DEFAULT now())")
        for name in ("064_mcp_hub.sql", "102_hub_categories.sql"):
            await conn.execute(_sql(name))
        yield conn
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


async def _generation(conn: asyncpg.Connection, slug: str = "telegram") -> int:
    return await conn.fetchval("SELECT access_generation FROM hub_upstreams "
                               "WHERE project = 'personal' AND slug = $1", slug)


@pytest.mark.asyncio
async def test_generation_changes_on_enable_disable_and_repoint_only(hub_db):
    await hub_db.execute(_sql(MIGRATION))
    await hub_db.execute(_sql(MIGRATION))  # idempotent
    first = await _generation(hub_db)
    other = await _generation(hub_db, "google")
    await hub_db.execute("UPDATE hub_upstreams SET health = 'ok', tool_count = 3, "
                         "last_ok_at = now() WHERE slug = 'telegram'")
    assert await _generation(hub_db) == first, "health checks must not change the generation"
    seen = {first}
    for change in ("enabled = TRUE", "url = 'http://mcp:8000/mcp/telegram-hub'", "enabled = FALSE",
                   "enabled = TRUE"):
        await hub_db.execute(f"UPDATE hub_upstreams SET {change} WHERE slug = 'telegram'")
        now = await _generation(hub_db)
        assert now not in seen, change
        seen.add(now)
    assert await _generation(hub_db, "google") == other
    # a row deleted and created again never reuses a generation
    await hub_db.execute("DELETE FROM hub_upstreams WHERE slug = 'telegram'")
    await hub_db.execute("INSERT INTO hub_upstreams (project, slug) VALUES ('personal', 'telegram')")
    assert await _generation(hub_db) not in seen


@pytest.mark.asyncio
async def test_rollback_removes_only_the_generation(hub_db):
    await hub_db.execute(_sql(MIGRATION))
    before = await hub_db.fetchval("SELECT count(*) FROM hub_upstreams")
    await hub_db.execute(_rollback(MIGRATION))
    assert await hub_db.fetchval("SELECT count(*) FROM hub_upstreams") == before
    assert not await hub_db.fetchval("SELECT count(*) FROM information_schema.columns WHERE "
                                     "table_schema = current_schema() AND column_name = 'access_generation'")
    await hub_db.execute("UPDATE hub_upstreams SET enabled = TRUE WHERE slug = 'telegram'")
    await hub_db.execute(_sql(MIGRATION))  # and applies again
