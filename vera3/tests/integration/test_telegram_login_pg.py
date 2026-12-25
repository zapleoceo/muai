"""PostgreSQL: миграция 140. Накат, повтор, параллельные предъявления из двух пулов, откат и снова накат."""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager

import asyncpg
import pytest
from dashboard.console import sso_repo
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_finance_tables_pg import _sql, _test_url

UP = "140_telegram_login_redemptions.sql"
DOWN = "rollback/140_telegram_login_redemptions.down.sql"


@pytest.mark.asyncio
async def test_one_signature_passes_once_across_processes(monkeypatch):
    url = _test_url()
    schema = "tglogin_" + uuid.uuid4().hex
    admin = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    # два пула соединений вместо двух процессов дашборда: общего в памяти у погашения нет
    engines = [create_async_engine(url, pool_size=5, connect_args={"server_settings": {"search_path": schema}})
               for _ in range(2)]
    factories = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    calls = iter(range(1000))

    @asynccontextmanager
    async def session():
        async with factories[next(calls) % 2].begin() as s:
            yield s

    monkeypatch.setattr(sso_repo, "get_session", session)
    try:
        await admin.execute(_sql(UP))
        results = await asyncio.gather(*(sso_repo.redeem_signature("one") for _ in range(10)))
        assert sorted(results) == [False] * 9 + [True]
        await admin.execute(_sql(UP))  # повтор ничего не стирает
        assert await sso_repo.redeem_signature("one") is False
        assert await sso_repo.redeem_signature("another") is True

        await admin.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY)")
        await admin.execute("INSERT INTO schema_migrations VALUES ('140_telegram_login_redemptions')")
        await admin.execute(_sql(DOWN))
        assert await admin.fetchval("SELECT to_regclass('telegram_login_redemptions')") is None
        assert await admin.fetchval("SELECT count(*) FROM schema_migrations") == 0
        await admin.execute(_sql(UP))
        assert await admin.fetchval("SELECT count(*) FROM telegram_login_redemptions") == 0
    finally:
        for engine in engines:
            await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()
