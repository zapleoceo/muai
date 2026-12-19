"""PostgreSQL: миграция 103 ставит «*» только записям Duet и DOT (решение владельца #13026),
не расширяет прав прежнего токена, не включает выключенного агента и не трогает остальных;
откат из файла миграции возвращает в точности прежнее состояние."""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
MIGRATION = "103_hub_full_agents.sql"
ROLLBACK = "-- Rollback: "
STAR = ["*"]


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


async def _agents(conn: asyncpg.Connection) -> dict[str, dict]:
    rows = await conn.fetch("SELECT name, token_hash, token_prefix, allow, enabled, tools_mode, "
                            "note FROM hub_agents")
    return {r["name"]: {**dict(r), "allow": json.loads(r["allow"])} for r in rows}


async def _agent(conn: asyncpg.Connection, name: str, allow: list[str], enabled: bool,
                 tools_mode: str, token: str) -> None:
    await conn.execute(
        "INSERT INTO hub_agents (name, token_hash, token_prefix, allow, enabled, tools_mode, note) "
        "VALUES ($1, $2, 'vhub_abcd', $3::jsonb, $4, $5, 'выдан владельцем')",
        name, token * 64, json.dumps(allow), enabled, tools_mode)


@pytest_asyncio.fixture
async def hub_db() -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(_url())
    schema = f"hub103_{uuid.uuid4().hex[:8]}"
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


async def _rolled_back(conn: asyncpg.Connection) -> None:
    await conn.execute(_rollback(MIGRATION))
    assert await conn.fetchval("SELECT to_regclass('hub_agents_pre103')") is None
    assert await conn.fetchval("SELECT count(*) FROM schema_migrations "
                               "WHERE version = '103_hub_full_agents'") == 0


@pytest.mark.asyncio
async def test_103_grants_star_to_new_duet_and_dot_only(hub_db):
    await _agent(hub_db, "codex", ["vera/room"], True, "full", "c")
    await _agent(hub_db, "probe", ["sniffer"], False, "catalog", "p")
    before = await _agents(hub_db)

    await hub_db.execute(_sql(MIGRATION))
    after = await _agents(hub_db)
    for name in ("claude-duet", "dot"):
        agent = after[name]
        assert (agent["allow"], agent["enabled"], agent["tools_mode"], agent["token_prefix"]) == \
            (STAR, True, "full", "oauth")
        assert len(agent["token_hash"]) == 64
    assert after["claude-duet"]["token_hash"] != after["dot"]["token_hash"]
    assert {k: after[k] for k in before} == before, "чужие записи не меняются"

    await hub_db.execute(_sql(MIGRATION))
    assert await _agents(hub_db) == after, "повторный прогон ничего не меняет"

    await _rolled_back(hub_db)
    assert await _agents(hub_db) == before


@pytest.mark.asyncio
async def test_103_existing_restricted_or_disabled_records_get_star_without_widening_old_token(
        hub_db):
    await _agent(hub_db, "dot", ["vera/room"], False, "full", "d")
    await _agent(hub_db, "claude-duet", ["sniffer"], True, "catalog", "e")
    await _agent(hub_db, "codex", ["vera/room"], False, "full", "c")
    before = await _agents(hub_db)

    await hub_db.execute(_sql(MIGRATION))
    await hub_db.execute(_sql(MIGRATION))
    after = await _agents(hub_db)
    for name in ("dot", "claude-duet"):
        old, new = before[name], after[name]
        assert new["allow"] == STAR
        assert new["enabled"] == old["enabled"], "выключенный владельцем агент не включается"
        assert new["tools_mode"] == old["tools_mode"]
        assert new["token_hash"] != old["token_hash"], "старый токен не получает «*»"
        assert new["token_prefix"] == "oauth"
    assert after["codex"] == before["codex"], "выключенная чужая запись не меняется"
    old_tokens = {before[n]["token_hash"] for n in ("dot", "claude-duet")}
    assert not old_tokens & {a["token_hash"] for a in after.values()}

    await _rolled_back(hub_db)
    assert await _agents(hub_db) == before, "откат возвращает в точности прежние права и токены"
