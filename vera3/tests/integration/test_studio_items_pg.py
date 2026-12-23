"""PostgreSQL: migration 084, the Studio advisory lock, JSONB fields and the unique job index."""
from __future__ import annotations

import asyncio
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
        await st.put("attempt", "a1", {"at": st.clock(), "agent": "staff-pulse", "job_id": 7})
        await st.put("attempt", "a2", {"at": "2000-01-01T00:00:00+00:00", "agent": "staff-pulse"})
        assert await st.used_today("staff-pulse") == 1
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
