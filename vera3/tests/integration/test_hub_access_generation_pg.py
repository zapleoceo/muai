"""PostgreSQL: migration 109 gives hub_upstreams and hub_agents a generation that changes on every
enable, disable, repoint or allow change, never repeats, leaves other updates alone, and its
rollback first revokes pending hub sends and keeps the counter, so old approvals stay dead."""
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
        for name in ("064_mcp_hub.sql", "102_hub_categories.sql", "080_telegram_duet_pending.sql"):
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


async def _agent_generation(conn: asyncpg.Connection, name: str) -> int:
    return await conn.fetchval("SELECT access_generation FROM hub_agents WHERE name = $1", name)


async def _agent(conn: asyncpg.Connection, name: str, allow: str = '["*"]') -> None:
    await conn.execute("INSERT INTO hub_agents (name, token_hash, token_prefix, allow) "
                       "VALUES ($1, $2, 'oauth', $3::jsonb)", name, name.ljust(64, "0"), allow)


async def _send(conn: asyncpg.Connection, send_id: str, family: str, status: str) -> None:
    await conn.execute(
        "INSERT INTO telegram_duet_pending (id, client_id, grant_family, chat_id, payload_hash, "
        "status, text, created_at, expires_at) VALUES ($1, 'c', $2, 1, 'h', $3, 'secret text', "
        "now(), now() + interval '10 minutes')", send_id, family, status)


@pytest.mark.asyncio
async def test_agent_generation_changes_on_enabled_and_allow_only(hub_db):
    await _agent(hub_db, "dot")
    await _agent(hub_db, "codex", '["vera/room"]')
    await hub_db.execute(_sql(MIGRATION))
    first, other = await _agent_generation(hub_db, "dot"), await _agent_generation(hub_db, "codex")
    await hub_db.execute("UPDATE hub_agents SET last_seen_at = now(), note = 'x' WHERE name = 'dot'")
    assert await _agent_generation(hub_db, "dot") == first
    seen = {first}
    for change in ("allow = '[\"vera\"]'::jsonb", "allow = '[\"*\"]'::jsonb", "enabled = FALSE",
                   "enabled = TRUE"):
        await hub_db.execute(f"UPDATE hub_agents SET {change} WHERE name = 'dot'")
        now = await _agent_generation(hub_db, "dot")
        assert now not in seen, change
        seen.add(now)
    assert await _agent_generation(hub_db, "codex") == other


@pytest.mark.asyncio
async def test_rollback_revokes_pending_hub_sends_keeps_the_counter_and_stays_revoked(hub_db):
    await _agent(hub_db, "dot")
    await hub_db.execute(_sql(MIGRATION))
    await _send(hub_db, "a" * 32, "hub:dot:1:1", "pending")
    await _send(hub_db, "b" * 32, "hub:dot:1:1", "approved")
    await _send(hub_db, "c" * 32, "hub:dot:1:1", "sent")
    await _send(hub_db, "d" * 32, "oauth-family-1", "pending")
    used = await _generation(hub_db)

    await hub_db.execute(_rollback(MIGRATION))
    states = {r["id"][0]: (r["status"], r["text"]) for r in
              await hub_db.fetch("SELECT id, status, text FROM telegram_duet_pending")}
    assert states == {"a": ("revoked", None), "b": ("revoked", None), "c": ("sent", "secret text"),
                      "d": ("pending", "secret text")}, "only pending hub sends are revoked"
    assert await hub_db.fetchval("SELECT count(*) FROM hub_agents") == 1
    assert await hub_db.fetchval("SELECT count(*) FROM information_schema.columns WHERE "
                                 "table_schema = current_schema() AND column_name = 'access_generation'") == 0

    await hub_db.execute(_sql(MIGRATION))  # up again
    assert await _generation(hub_db) > used, "the sequence kept going: no old generation comes back"
    assert await _agent_generation(hub_db, "dot") > used
    assert await hub_db.fetchval("SELECT status FROM telegram_duet_pending WHERE id = $1", "a" * 32) == "revoked"
    assert await hub_db.fetchval("SELECT status FROM telegram_duet_pending WHERE id = $1", "b" * 32) == "revoked"


@pytest.mark.asyncio
async def test_rollback_removes_only_the_generations(hub_db):
    await hub_db.execute(_sql(MIGRATION))
    before = await hub_db.fetchval("SELECT count(*) FROM hub_upstreams")
    await hub_db.execute(_rollback(MIGRATION))
    assert await hub_db.fetchval("SELECT count(*) FROM hub_upstreams") == before
    await hub_db.execute("UPDATE hub_upstreams SET enabled = TRUE WHERE slug = 'telegram'")
    await hub_db.execute(_sql(MIGRATION))  # and applies again
