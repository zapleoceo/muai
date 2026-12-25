"""The openai/session measurement on Postgres: a busy table or pool never holds a sign-in, and nothing leaks."""
from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def engine(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("ROOM_OAUTH_KEY", "unit-test-room-key-not-production-0123456789")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_console, models_room  # noqa: F401

    if engine_mod._engine is not None:
        await engine_mod.close_engine()
    engine = await engine_mod.init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield engine
    await engine_mod.close_engine()


async def _sign_in() -> tuple[dict, float]:
    """The wrapper around a sign-in that itself succeeds, and how long the caller waited."""
    from vera_mcp.auth import CLIENT_SCOPE_KEY
    from vera_mcp.session_probe import session_probe

    async def hello(ctx, session=None):
        return {"ok": True}

    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: "dot"}, headers={})
    ctx = SimpleNamespace(request_context=SimpleNamespace(request=request, meta={"openai/session": "chat"}))
    started = time.monotonic()
    result = await asyncio.wait_for(session_probe(hello)(ctx, session="DOT"), 15)
    return result, time.monotonic() - started


async def _recorded() -> int:
    from vera_mcp.session_probe import PROBE_KIND
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_console import ConsoleStudioItemRow as Item

    async with get_session() as s:
        return await s.scalar(select(func.count()).select_from(Item).where(Item.kind == PROBE_KIND))


async def test_a_locked_table_does_not_hold_the_sign_in(engine):
    async with engine.connect() as blocker:
        await blocker.execute(text("LOCK TABLE console_studio_items IN ACCESS EXCLUSIVE MODE"))
        result, waited = await _sign_in()
        assert result == {"ok": True} and 2.5 < waited < 6
        assert engine.pool.checkedout() == 1  # Only the blocker: the cancelled write returned its connection.
        # pg_locks spans the whole server, and CI workers share it: count the waits for this table only.
        waiting = await blocker.scalar(text(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = 'console_studio_items'::regclass"))
        assert waiting == 0  # Its query is gone from the server too.
        await blocker.rollback()
    assert await _recorded() == 0  # A cancelled write does not appear later.
    result, waited = await _sign_in()
    assert result == {"ok": True} and waited < 2.5 and await _recorded() == 1


async def test_an_exhausted_pool_does_not_hold_the_sign_in(engine):
    held = [await engine.connect() for _ in range(engine.pool.size() + engine.pool._max_overflow)]
    try:
        result, waited = await _sign_in()
        assert result == {"ok": True} and 2.5 < waited < 6
    finally:
        for connection in held:
            await connection.close()
    assert engine.pool.checkedout() == 0
    await _sign_in()
    assert await _recorded() == 1
