"""Миграция 071 и конструктор агентов на живом Postgres (изолированная схема)."""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import AgentDraft, AssignmentDraft, Connector
from vera_shared.office.ports.model_gateway import ModelInfo

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/071_agent_builder.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]
OUT = {"type": "object", "required": ["kind"]}
CATALOG = (ModelInfo("claude-sub", True, ("batch",)),)


def _sql() -> str:
    return "\n".join(ln for ln in MIGRATION.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))


@pytest_asyncio.fixture
async def db(monkeypatch):
    schema = "agents_" + uuid.uuid4().hex
    c = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await c.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(builder, "get_session", session)
    try:
        await c.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text, "
                        "applied_at timestamp DEFAULT now())")
        await c.execute(_sql())
        yield c
    finally:
        await engine.dispose()
        await c.execute(f"DROP SCHEMA {schema} CASCADE")
        await c.close()


async def test_migration_is_idempotent_and_holds_constraints(db):
    await db.execute(_sql())
    assert await db.fetchval("SELECT count(*) FROM schema_migrations "
                             "WHERE version = '071_agent_builder'") == 1
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("INSERT INTO agent_defs (agent_def_id, version, name, model, app, "
                         "changed_by) VALUES ('a', 1, 'n', 'm', 'other', 'x')")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db.execute("INSERT INTO agent_connectors (agent_def_id, version, connector) "
                         "VALUES ('ghost', 1, 'vera')")


async def test_builder_round_trip_on_postgres(db):
    draft = AgentDraft(agent_def_id="sim-marina", name="Марина", model="claude-sub",
                       app="sim", persona="Ты Марина.", active=True,
                       connectors=(Connector("sim/media", ("list_albums",)),))
    await builder.save_agent_def(draft, expected_version=0, changed_by="owner", catalog=CATALOG)
    await builder.add_assignment(AssignmentDraft(
        assignment_id="reply", agent_def_id="sim-marina", prompt="Ответь.",
        output_schema=OUT, schedule="*/5 * * * *"), catalog=CATALOG)
    await builder.save_agent_def(draft, expected_version=1, changed_by="owner", catalog=CATALOG)
    agent, job = await builder.load_for_run("reply", "sim")
    assert (agent.version, agent.connectors, job.deadline_s) == (1, (), 600)
    [latest] = await builder.list_agent_defs("sim")
    assert (latest["version"], latest["connectors"]) == (
        2, [{"grant": "sim/media", "tools": ["list_albums"]}])
    with pytest.raises(builder.AgentVersionConflict):
        await builder.save_agent_def(draft, expected_version=1, changed_by="owner",
                                     catalog=CATALOG)
