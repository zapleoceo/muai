"""PostgreSQL: миграция 169 заводит codex-cloud только с ролью разработчика и не включает выключенного."""
from __future__ import annotations

import pytest
from test_hub_agents_migration_pg import _agent, _agents, _sql, hub_db  # noqa: F401

pytestmark = pytest.mark.asyncio
MIGRATION = "169_hub_codex_cloud.sql"
ROLLBACK = "rollback/169_hub_codex_cloud.down.sql"


async def test_codex_cloud_gets_only_the_developer_role(hub_db):  # noqa: F811
    await _agent(hub_db, "claude-cloud", ["@developer"], True, "full", "a")
    before = await _agents(hub_db)
    await hub_db.execute(_sql(MIGRATION))
    made = await _agents(hub_db)
    agent = made.pop("codex-cloud")
    assert (agent["allow"], agent["enabled"], agent["token_prefix"]) == (["@developer"], True, "oauth")
    assert made == before
    await hub_db.execute(_sql(ROLLBACK))
    assert await _agents(hub_db) == before
    await hub_db.execute(_sql(MIGRATION))                 # повтор убранного не возвращает
    assert await _agents(hub_db) == before


async def test_an_existing_record_stays_as_the_owner_left_it(hub_db):  # noqa: F811
    await _agent(hub_db, "codex-cloud", ["vera/room"], False, "full", "b")
    before = await _agents(hub_db)
    await hub_db.execute(_sql(MIGRATION))
    assert await _agents(hub_db) == before
    await hub_db.execute(_sql(ROLLBACK))
    assert await _agents(hub_db) == before
