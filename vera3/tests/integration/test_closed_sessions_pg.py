"""PostgreSQL: миграция 147 и общий замок выдачи входа и выхода, два пула соединений."""
from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from dashboard import closed_sessions
from dashboard import closed_sessions_repo as repo
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_finance_tables_pg import _sql, _test_url
from vera_shared.timeutil import utc_naive_now

UP = "147_closed_sessions.sql"
DOWN = "rollback/147_closed_sessions.down.sql"
SID = "a" * 32
LOCK = f"SELECT pg_advisory_xact_lock({repo.LOCK_KEY})"
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def admin(monkeypatch):
    """Соединение теста; код ходит в ту же схему через два других пула."""
    url = _test_url()
    schema = "closed_" + uuid.uuid4().hex
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:", 1))
    await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engines = [create_async_engine(url, pool_size=5, connect_args={"server_settings": {"search_path": schema}})
               for _ in range(2)]
    factories = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    calls = iter(range(1000))

    @asynccontextmanager
    async def session():
        async with factories[next(calls) % 2]() as s:
            yield s

    monkeypatch.setattr(repo, "get_session", session)
    closed_sessions.forget()
    await conn.execute(_sql("081_console_revoked_sessions.sql"))
    await conn.execute(_sql(UP))
    yield conn
    closed_sessions.forget()
    for engine in engines:
        await engine.dispose()
    await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    await conn.close()


async def waiting(conn, count: int) -> None:
    """Дождаться, пока столько сеансов встанут на замок."""
    async with asyncio.timeout(3):
        while await conn.fetchval("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                                  " AND objid = $1::bigint::oid", repo.LOCK_KEY) < count:
            await asyncio.sleep(0.02)


async def test_the_migration_and_parallel_logouts(admin):
    now = utc_naive_now()
    assert await repo.find("one", SID) == (False, None)
    await admin.execute("INSERT INTO closed_sessions VALUES ('old', $1)", now - repo.KEEP - timedelta(days=1))
    await asyncio.gather(*(repo.revoke("one") for _ in range(8)), *(repo.revoke(repo.ALL, lambda: now) for _ in range(4)))
    await admin.execute(_sql(UP))  # повтор ничего не стирает
    assert await repo.find("one") == (True, now) and await repo.find("two", SID) == (False, now)
    await asyncio.gather(*(repo.revoke("three", console_sid=SID) for _ in range(5)))
    assert await admin.fetchval("SELECT count(*) FROM console_revoked_sessions") == 1
    assert (await repo.find("two", SID))[0] is True
    assert await admin.fetchval("SELECT count(*) FROM closed_sessions") == 3

    await admin.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY)")
    await admin.execute("INSERT INTO schema_migrations VALUES ('147_closed_sessions')")
    await admin.execute(_sql(DOWN))
    assert await admin.fetchval("SELECT to_regclass('closed_sessions')") is None
    assert await admin.fetchval("SELECT count(*) FROM schema_migrations") == 0
    await admin.execute(_sql(UP))
    assert await repo.find("one") == (False, None)


async def test_a_login_waits_for_the_logout_and_sees_its_boundary(admin):
    old = int(time.time()) - 60
    async with admin.transaction():
        await admin.execute(LOCK)
        login = asyncio.create_task(closed_sessions.admit("k", old))
        await waiting(admin, 1)
        await admin.execute("INSERT INTO closed_sessions VALUES ('all', $1)", utc_naive_now())
    assert await login is None


async def test_a_logout_waits_for_the_login_and_closes_it(admin, monkeypatch):
    """Секунда сменилась, пока выход ждал: граница берётся после ожидания."""
    async with admin.transaction():
        await admin.execute(LOCK)
        logout = asyncio.create_task(closed_sessions.close_all())
        await waiting(admin, 1)
        later = int(time.time()) + 5
        monkeypatch.setattr(closed_sessions.time, "time", lambda: later)
    await logout
    stored = await admin.fetchval("SELECT closed_at FROM closed_sessions WHERE session_sha256 = 'all'")
    assert int(stored.replace(tzinfo=UTC).timestamp()) >= later and closed_sessions.is_closed("k", later)


async def test_parallel_logins_and_logouts_leave_no_open_login(admin):
    old = int(time.time()) - 60
    async with asyncio.timeout(10):
        results = await asyncio.gather(*(closed_sessions.close_all(SID) if n % 4 == 3 else closed_sessions.admit("k", old)
                                         for n in range(16)))
    boundary = (await repo.find("k"))[1].replace(tzinfo=UTC)
    issued = [datetime.fromtimestamp(at, UTC) for at in results if at is not None]
    assert all(at <= boundary for at in issued)
    assert await closed_sessions.admit("k", old) is None


async def test_a_busy_lock_is_a_short_refusal(admin, monkeypatch):
    monkeypatch.setattr(closed_sessions, "CHECK_TIMEOUT_S", 0.3)
    async with admin.transaction():
        await admin.execute(LOCK)
        for call in (closed_sessions.admit("k", int(time.time())), closed_sessions.close_all()):
            with pytest.raises(closed_sessions.SessionCheckUnavailable):
                await call
