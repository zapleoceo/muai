"""Сроки Postgres из engine на живой базе: server_settings, lock_timeout на advisory-замке,
statement_timeout и `allow_longer` (SET LOCAL до конца транзакции)."""
from __future__ import annotations

import asyncio
import os
import time

import asyncpg
import pytest
from dashboard.console.studio_team import repo as studio_repo
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from vera_shared.db.engine import _connect_args, _ping_idle, allow_longer

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = URL.replace("postgresql+asyncpg:", "postgresql:", 1)
KEY = 7_777_134
LOCK_TIMEOUT = "55P03"
QUERY_CANCELED = "57014"
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_S", "0.6")
    monkeypatch.setenv("DB_LOCK_TIMEOUT_S", "0.3")
    monkeypatch.setenv("DB_IDLE_IN_TRANSACTION_TIMEOUT_S", "60")
    monkeypatch.setenv("DB_APPLICATION_NAME", "vera3-limits-test")
    return create_async_engine(URL, connect_args=_connect_args(URL))


async def _holder(key: int) -> asyncpg.Connection:
    """Чужая транзакция держит pg_advisory_xact_lock(key)."""
    conn = await asyncpg.connect(DSN)
    await conn.execute("BEGIN")
    await conn.execute("SELECT pg_advisory_xact_lock($1)", key)
    return conn


def _sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


async def test_every_connection_gets_the_limits(engine):
    try:
        async with engine.connect() as conn:
            got = (await conn.execute(text(
                "SELECT current_setting('application_name'), current_setting('statement_timeout'),"
                " current_setting('lock_timeout'),"
                " current_setting('idle_in_transaction_session_timeout')"))).one()
        assert tuple(got) == ("vera3-limits-test", "600ms", "300ms", "1min")
    finally:
        await engine.dispose()


async def test_a_connection_lost_in_the_pool_is_replaced(engine):
    _ping_idle(engine)
    try:
        async with engine.connect() as conn:
            lost = await conn.scalar(text("SELECT pg_backend_pid()"))
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT pg_backend_pid()")) == lost
        killer = await asyncpg.connect(DSN)
        await killer.execute("SELECT pg_terminate_backend($1)", lost)
        await killer.close()
        await asyncio.sleep(0.2)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT pg_backend_pid()")) != lost
    finally:
        await engine.dispose()


async def test_lock_timeout_applies_to_advisory_lock(engine):
    holder = await _holder(KEY)
    try:
        started = time.monotonic()
        with pytest.raises(DBAPIError) as caught:
            async with engine.begin() as conn:
                await conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": KEY})
        assert _sqlstate(caught.value) == LOCK_TIMEOUT
        assert time.monotonic() - started < 3
    finally:
        await holder.close()
        await engine.dispose()


async def test_allow_longer_waits_for_the_advisory_lock(engine):
    holder = await _holder(KEY)

    async def release_later() -> None:
        await asyncio.sleep(1.0)  # дольше общих lock_timeout 0.3 с и statement_timeout 0.6 с
        await holder.execute("COMMIT")

    try:
        releasing = asyncio.create_task(release_later())
        async with engine.begin() as conn:
            await allow_longer(conn, lock_s=10)
            await conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": KEY})
            assert (await conn.execute(text("SHOW lock_timeout"))).scalar_one() == "10s"
        await releasing
        async with engine.connect() as conn:  # SET LOCAL кончился с транзакцией
            assert (await conn.execute(text("SHOW lock_timeout"))).scalar_one() == "300ms"
    finally:
        await holder.close()
        await engine.dispose()


async def test_studio_lock_waits_longer_than_the_default(engine):
    holder = await _holder(studio_repo.LOCK_KEY)

    async def release_later() -> None:
        await asyncio.sleep(1.0)
        await holder.execute("COMMIT")

    try:
        releasing = asyncio.create_task(release_later())
        async with AsyncSession(engine) as s, s.begin():
            await studio_repo.lock_all(s)
        await releasing
    finally:
        await holder.close()
        await engine.dispose()


async def test_statement_timeout_and_allow_longer(engine):
    try:
        with pytest.raises(DBAPIError) as caught:
            async with engine.begin() as conn:
                await conn.execute(text("SELECT pg_sleep(1)"))
        assert _sqlstate(caught.value) == QUERY_CANCELED
        async with engine.begin() as conn:
            await allow_longer(conn, statement_s=5, idle_s=0)
            await conn.execute(text("SELECT pg_sleep(0.9)"))
            assert (await conn.execute(text(
                "SHOW idle_in_transaction_session_timeout"))).scalar_one() == "0"
    finally:
        await engine.dispose()
