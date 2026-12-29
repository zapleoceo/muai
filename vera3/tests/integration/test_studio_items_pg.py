"""PostgreSQL: migration 084, the Studio advisory lock, JSONB fields and the unique job index."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/084_console_studio_items.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


async def test_items_lock_fields_and_job_index(monkeypatch):
    schema = "studio_" + uuid.uuid4().hex
    admin = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, pool_size=5,
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(st, "get_session", session)
    try:
        migration = MIGRATION.read_text(encoding="utf-8")
        await admin.execute(migration)
        await admin.execute(migration)
        await st.put("attempt", "a1", {"at": st.clock(), "agent": "staff-prism", "job_id": 7})
        await st.put("attempt", "a2", {"at": "2000-01-01T00:00:00+00:00", "agent": "staff-prism"})
        assert await st.used_today("staff-prism") == 1
        with pytest.raises(Exception, match="ux_console_studio_items_job"):
            await st.put("attempt", "a3", {"at": st.clock(), "agent": "staff-iris", "job_id": 7})
        await st.put("run", "r1", {"at": "2026-12-01T00:00:00+00:00", "state": "done"})
        await st.put("run", "r2", {"at": "2026-12-02T00:00:00+00:00", "state": "queued"})
        assert [r["id"] for r in await st.rows("run")] == ["r2", "r1"]
        assert [r["id"] for r in await st.rows("run", pending=True)] == ["r2"]

        await admin.execute("BEGIN")
        await admin.execute("SELECT pg_advisory_xact_lock($1)", repo.LOCK_KEY)

        async def edit() -> None:
            async with st.atomic():
                await st.edit("plan", "p", 0, {"title": "T"})

        waiting = asyncio.create_task(edit())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await admin.execute("COMMIT")
        await asyncio.wait_for(waiting, 5)
        assert (await st.require("plan", "p"))["rev"] == 1
    finally:
        await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


@pytest.mark.parametrize("morning_enabled", [False, True])
async def test_staff_pulse_removal_keeps_journal_and_enabled_plans(morning_enabled):
    schema = "studio_" + uuid.uuid4().hex
    admin = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")

    async def run(path: Path) -> None:
        lines = path.read_text(encoding="utf-8").splitlines()
        await admin.execute("\n".join(line for line in lines if not line.startswith("\\")))

    def step(agent: str, prompt: str = "p") -> dict:
        return {"agent": agent, "prompt": prompt, "review": True, "version": 1, "policy": 1}

    async def put(kind: str, key: str, body: dict) -> None:
        await admin.execute("INSERT INTO console_studio_items VALUES ($1,$2,$3::jsonb)",
                            kind, key, json.dumps(body, ensure_ascii=False))

    old_prompt = "Проверь выводы диспетчера по статистике и предложи приоритеты."
    try:
        await admin.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text)")
        await run(MIGRATION)
        await run(MIGRATION.with_name("071_agent_builder.sql"))
        for key, version in (("staff-pulse", 1), ("staff-pulse", 2), ("staff-iris", 1)):
            await admin.execute(
                "INSERT INTO agent_defs (agent_def_id, version, name, model, app, changed_by) "
                "VALUES ($1,$2,'A','m','vera','t')", key, version)
        await admin.execute("INSERT INTO agent_connectors (agent_def_id, version, connector) "
                            "VALUES ('staff-pulse',1,'c')")
        await put("policy", "staff-pulse", {"rev": 1, "peers": ["staff-iris"]})
        retained = ("staff-atlas", "staff-iris", "staff-pixel", "staff-prism")
        for agent in retained:
            await put("policy", agent, {"rev": 1, "peers": ["staff-luna", "staff-pulse"]})
        await put("dep_grant", "staff-pulse", {"rev": 1})
        await put("plan", "archived", {"rev": 7, "enabled": False, "archived": True,
                                       "steps": [step("staff-pulse")]})
        await put("plan", "morning", {"rev": 1, "enabled": morning_enabled, "steps": [
            step("staff-pulse"), step("staff-iris", old_prompt), step("staff-atlas")]})
        await put("plan", "health", {"rev": 1, "enabled": False,
                                     "steps": [step("staff-pulse"), step("staff-pixel")]})
        await put("plan", "live", {"rev": 1, "enabled": True, "steps": [step("staff-pulse")]})
        journal = {"rev": 1, "agent": "staff-pulse", "steps": [step("staff-pulse")]}
        for kind in ("run", "attempt", "dep_event"):
            await put(kind, "r1", journal)

        removal = MIGRATION.with_name("155_remove_staff_pulse.sql")
        assert f"pg_advisory_xact_lock({repo.LOCK_KEY})" in removal.read_text(encoding="utf-8")
        await run(removal)
        await run(removal)

        items = {(r["kind"], r["id"]): json.loads(r["body"])
                 for r in await admin.fetch("SELECT kind, id, body::text AS body FROM console_studio_items")}
        assert set(items) == ({("policy", agent) for agent in retained}
                              | {("plan", key) for key in ("morning", "health", "live")}
                              | {(kind, "r1") for kind in ("run", "attempt", "dep_event")})
        for agent in retained:
            assert items["policy", agent] == {"rev": 1, "peers": ["staff-luna"]}
        assert items["plan", "health"]["steps"] == [step("staff-pixel")]
        morning = items["plan", "morning"]
        assert morning["rev"] == 1
        if morning_enabled:
            assert morning["steps"] == [
                step("staff-pulse"), step("staff-iris", old_prompt), step("staff-atlas")]
        else:
            assert [s["agent"] for s in morning["steps"]] == ["staff-iris", "staff-atlas"]
            assert morning["steps"][0]["prompt"] == "Проверь очередь по статистике и предложи приоритеты."
        assert [s["agent"] for s in items["plan", "live"]["steps"]] == ["staff-pulse"]
        for kind in ("run", "attempt", "dep_event"):
            assert items[kind, "r1"] == journal
        assert [r[0] for r in await admin.fetch("SELECT agent_def_id FROM agent_defs")] == ["staff-iris"]
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()
