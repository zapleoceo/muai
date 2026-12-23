"""PostgreSQL: миграция 072 и погашение кода входа под параллельной нагрузкой."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
from dashboard.console import sso_repo
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/072_console_sso_redemptions.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


async def test_parallel_redemptions_of_one_code_let_exactly_one_through(monkeypatch):
    schema = "console_" + uuid.uuid4().hex
    admin = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, pool_size=10,
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(sso_repo, "get_session", session)
    try:
        migration = MIGRATION.read_text(encoding="utf-8")
        await admin.execute(migration)
        await admin.execute(migration)
        results = await asyncio.gather(*(sso_repo.redeem("one-code") for _ in range(10)))
        assert sorted(results) == [False] * 9 + [True]
        assert await sso_repo.redeem("another-code") is True
    finally:
        await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()
