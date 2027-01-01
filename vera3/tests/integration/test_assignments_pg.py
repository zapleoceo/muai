"""PostgreSQL: one key starts one run across connections, and a reader never sees a false failure."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/084_console_studio_items.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


@pytest.fixture
def assignments(monkeypatch):
    # The console reads TOKEN_SECRET on import, the integration run does not set it.
    monkeypatch.setenv("TOKEN_SECRET", os.environ.get("TOKEN_SECRET") or "x" * 64)
    from dashboard.console import assignments as module
    return module


@asynccontextmanager
async def _database(monkeypatch, assignments):
    from dashboard.console.studio_team import state as st

    schema = "assign_" + uuid.uuid4().hex
    admin = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, pool_size=10, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(st, "get_session", session)
    # Only the lock in the database may separate the calls.
    monkeypatch.setattr(st, "_local_lock", asyncio.Lock)
    try:
        await admin.execute(MIGRATION.read_text(encoding="utf-8"))
        yield admin
    finally:
        assignments._live.clear()
        await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


async def test_parallel_calls_with_one_key_pay_once(monkeypatch, assignments):
    gate = asyncio.Event()

    async def work(job):
        await gate.wait()
        return {"role": "translator", "tool": "translate", "reason": "r", "result": "ok"}

    paid = AsyncMock(side_effect=work)
    monkeypatch.setattr(assignments, "assign_employee", paid)
    key = str(uuid.uuid4())
    job = assignments.NewAssignment(role="translator", task="Hello", request_id=key)
    async with _database(monkeypatch, assignments) as admin:
        old = '{"id":"old-row-1","at":"2020-01-01T00:00:00.000+00:00","state":"done"}'
        await admin.execute("INSERT INTO console_studio_items VALUES ('assignment', 'old-row-1', $1::jsonb)", old)
        rows = await asyncio.gather(*[assignments.assign(job) for _ in range(6)])
        assert [(r["id"], r["state"]) for r in rows] == [(key, "running")] * 6

        async def watch():
            seen = []
            while not seen or seen[-1] == "running":
                one, listed = await asyncio.gather(assignments.assignment(key), assignments.recent_assignments())
                if not gate.is_set():
                    assert listed.items[0].state == one.state == "running"
                    gate.set()
                seen += [listed.items[0].state, one.state]
            return seen

        watchers = [watch() for _ in range(3)]
        states = {state for seen in await asyncio.wait_for(asyncio.gather(*watchers), 20) for state in seen}
        assert states == {"running", "done"}
        while assignments._tasks:
            await asyncio.gather(*assignments._tasks)
            # Already-finished tasks can make gather return before the discard callbacks run.
            await asyncio.sleep(0)
        assert paid.await_count == 1
        stored = await admin.fetch("SELECT id, body->>'state' AS state FROM console_studio_items")
        assert [tuple(r) for r in stored] == [(key, "done")]
