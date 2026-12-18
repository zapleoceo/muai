"""PostgreSQL: миграция 103 заводит Duet и DOT с «*», но не трогает существующие записи;
откат из файла миграции возвращает ровно прежнее состояние."""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import asyncpg
import pytest

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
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


async def _agents(conn: asyncpg.Connection) -> dict[str, tuple]:
    rows = await conn.fetch("SELECT name, allow, enabled, tools_mode, token_hash FROM hub_agents")
    return {r["name"]: (json.loads(r["allow"]), r["enabled"], r["tools_mode"], r["token_hash"])
            for r in rows}


@pytest.mark.asyncio
async def test_103_adds_full_agents_but_never_reenables_or_widens_existing():
    conn = await asyncpg.connect(_url())
    schema = f"hub103_{uuid.uuid4().hex[:8]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
        await conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text, "
                           "applied_at timestamp DEFAULT now())")
        for name in ("064_mcp_hub.sql", "102_hub_categories.sql"):
            await conn.execute(_sql(name))
        await conn.execute(
            "INSERT INTO hub_agents (name, token_hash, allow, enabled) "
            "VALUES ('dot', $1, '[\"vera/room\"]'::jsonb, FALSE)", "d" * 64)
        before = await _agents(conn)

        await conn.execute(_sql("103_hub_full_agents.sql"))
        await conn.execute(_sql("103_hub_full_agents.sql"))
        after = await _agents(conn)
        assert after["dot"] == before["dot"], "выключенный владельцем DOT остаётся выключенным"
        duet = after["claude-duet"]
        assert duet[:3] == (["*"], True, "full") and len(duet[3]) == 64

        await conn.execute(_rollback("103_hub_full_agents.sql"))
        assert await _agents(conn) == before
        assert await conn.fetchval("SELECT count(*) FROM schema_migrations "
                                   "WHERE version = '103_hub_full_agents'") == 0
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()
