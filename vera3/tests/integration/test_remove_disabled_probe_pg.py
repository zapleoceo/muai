"""The retired probe migration preserves active clients and historical calls."""
from __future__ import annotations

import pytest
from test_hub_agents_migration_pg import _agent, _sql
from test_hub_agents_migration_pg import hub_db as hub_db

pytestmark = pytest.mark.asyncio


async def test_remove_only_disabled_probe(hub_db):  # noqa: F811
    await _agent(hub_db, "probe", ["sniffer"], False, "catalog", "p")
    await _agent(hub_db, "other", ["vera"], False, "full", "o")
    await hub_db.execute(
        "INSERT INTO hub_calls (agent, upstream, tool, method, status) "
        "VALUES ('probe', 'sniffer', 'read', 'tools/call', 'ok')")
    for _ in range(2):
        await hub_db.execute(_sql("158_remove_disabled_probe.sql"))
    assert await hub_db.fetchval("SELECT count(*) FROM hub_agents WHERE name = 'probe'") == 0
    assert await hub_db.fetchval("SELECT count(*) FROM hub_agents WHERE name = 'other'") == 1
    assert await hub_db.fetchval("SELECT count(*) FROM hub_calls WHERE agent = 'probe'") == 1


async def test_preserve_reactivated_probe(hub_db):  # noqa: F811
    await _agent(hub_db, "probe", ["sniffer"], True, "catalog", "p")
    await hub_db.execute(_sql("158_remove_disabled_probe.sql"))
    assert await hub_db.fetchval("SELECT enabled FROM hub_agents WHERE name = 'probe'") is True
