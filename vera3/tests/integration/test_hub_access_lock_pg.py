"""PostgreSQL: право, выданное во время чужой правки, не теряется, обе правки видны в истории."""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import select
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub import access_log
from vera_shared.hub.repo_agents import create_agent, update_agent

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def agent_id(monkeypatch, pg_schema_reset):
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    await create_agent("probe", ["vera"])
    async with get_session() as s:
        ident = await s.scalar(select(HubAgentRow.id))
    yield ident
    await close_engine()


async def test_a_grant_waits_for_the_other_edit_and_keeps_it(agent_id):
    async with get_session() as s:
        row = await s.get(HubAgentRow, agent_id, with_for_update=True)
        waiting = asyncio.create_task(update_agent(agent_id, add=["aib/broker"]))
        done, _ = await asyncio.wait({waiting}, timeout=0.5)
        assert not done
        row.allow = ["sniffer/catalog", "vera"]
        await s.commit()
    await asyncio.wait_for(waiting, 10)
    async with get_session() as s:
        assert (await s.get(HubAgentRow, agent_id)).allow == ["aib/broker", "sniffer/catalog", "vera"]


async def test_simultaneous_grants_are_all_kept_and_written(agent_id):
    grants = ["aib/broker", "aib/video", "sniffer/catalog", "sniffer/owner"]
    await asyncio.gather(*(update_agent(agent_id, add=[grant]) for grant in grants))
    async with get_session() as s:
        assert (await s.get(HubAgentRow, agent_id)).allow == sorted([*grants, "vera"])
    rows = await access_log.recent(10)
    assert [row.tool for row in rows] == ["access"] * 4 + ["created"]
    assert rows[0].after["allow"] == sorted([*grants, "vera"])
