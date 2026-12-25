"""PostgreSQL: миграция 146. Накат, повтор, закрытие из двух пулов сразу, откат и снова накат."""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

import asyncpg
import pytest
from dashboard import closed_sessions_repo as repo
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_finance_tables_pg import _sql, _test_url
from vera_shared.timeutil import utc_naive_now

UP = "146_closed_sessions.sql"
DOWN = "rollback/146_closed_sessions.down.sql"
SID = "a" * 32


@pytest.mark.asyncio
async def test_closed_sessions_table_from_the_migration(monkeypatch):
    url = _test_url()
    schema = "closed_" + uuid.uuid4().hex
    admin = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engines = [create_async_engine(url, pool_size=5, connect_args={"server_settings": {"search_path": schema}})
               for _ in range(2)]
    factories = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    calls = iter(range(1000))

    @asynccontextmanager
    async def session():
        async with factories[next(calls) % 2]() as s:
            yield s

    monkeypatch.setattr(repo, "get_session", session)
    now = utc_naive_now()
    try:
        await admin.execute(_sql("081_console_revoked_sessions.sql"))
        await admin.execute(_sql(UP))
        assert await repo.find("one", SID) == (False, None)
        await admin.execute("INSERT INTO closed_sessions VALUES ('old', $1)", now - repo.KEEP - timedelta(days=1))
        await asyncio.gather(*(repo.revoke("one") for _ in range(10)), *(repo.revoke(repo.ALL, now) for _ in range(5)))
        await admin.execute(_sql(UP))  # повтор ничего не стирает
        assert await repo.find("one") == (True, now) and await repo.find("two", SID) == (False, now)
        await asyncio.gather(*(repo.revoke("three", None, SID) for _ in range(5)))
        assert await admin.fetchval("SELECT count(*) FROM console_revoked_sessions") == 1
        assert (await repo.find("two", SID))[0] is True
        assert await admin.fetchval("SELECT count(*) FROM closed_sessions") == 3

        await admin.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY)")
        await admin.execute("INSERT INTO schema_migrations VALUES ('146_closed_sessions')")
        await admin.execute(_sql(DOWN))
        assert await admin.fetchval("SELECT to_regclass('closed_sessions')") is None
        assert await admin.fetchval("SELECT count(*) FROM schema_migrations") == 0
        await admin.execute(_sql(UP))
        assert await repo.find("one") == (False, None)
    finally:
        for engine in engines:
            await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()
