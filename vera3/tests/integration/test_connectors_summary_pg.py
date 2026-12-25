# ruff: noqa: E402
"""Сводка коннекторов на живом Postgres: оборванный запрос, занятый пул, чужая блокировка."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import nullcontext

import asyncpg
import pytest
import pytest_asyncio
import vera_shared.db.engine as engine_mod

# Пульт читает их при импорте; значения те же, что в tests/unit/conftest.py.
for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)
from dashboard.console import connectors
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from vera_shared.db import (  # noqa: F401
    models,
    models_console,
    models_department,
    models_sources,
)

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = URL.replace("postgresql+asyncpg:", "postgresql:", 1)
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]
CATALOG = {"gmail", "telegram", "slack"}


@pytest_asyncio.fixture
async def pg(monkeypatch):
    """Своя схема и пул из одного соединения со сроком ожидания 1 с."""
    schema = "connectors_" + uuid.uuid4().hex
    conn = await asyncpg.connect(DSN)
    await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, pool_size=1, max_overflow=0, pool_timeout=1,
                                 connect_args={"server_settings": {"search_path": schema}})
    monkeypatch.setattr(engine_mod, "_engine", engine)
    monkeypatch.setattr(engine_mod, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    for name in ("WA_SOCKET", "ZALO_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    try:
        async with engine.begin() as setup:
            await setup.run_sync(engine_mod.Base.metadata.create_all)
        yield conn, engine
    finally:
        await engine.dispose()
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


async def _unknown() -> tuple[set[str], float]:
    started = asyncio.get_running_loop().time()
    rows = await connectors.connector_list()
    return {row["key"] for row in rows if row["state"] == "unknown"}, asyncio.get_running_loop().time() - started


async def test_one_broken_table_does_not_touch_the_others(pg, monkeypatch):
    conn, _ = pg
    assert (await _unknown())[0] == set()
    # Telegram читается первым в общем сеансе: за ним идут Gmail, Slack и отметка Listener.
    await conn.execute(f"DROP TABLE {connectors._MODELS['telegram'].__tablename__} CASCADE")
    assert (await _unknown())[0] == {"telegram"}
    # Без SAVEPOINT Postgres отвергает и следующие запросы: тест это действительно ловит.
    monkeypatch.setattr(AsyncSession, "begin_nested", lambda _self: nullcontext())
    assert (await _unknown())[0] == CATALOG | {"listener"}


async def test_busy_pool_costs_one_wait(pg):
    _, engine = pg
    async with engine.connect():
        unknown, spent = await _unknown()
    assert unknown == CATALOG | {"listener", "whatsapp", "zalo"}
    assert spent < 2.9     # при сложении ожиданий было бы не меньше 5 с


async def test_locked_table_is_cut_by_the_common_deadline(pg, monkeypatch):
    conn, _ = pg
    monkeypatch.setattr(connectors, "DATABASE_DEADLINE", 1)
    async with conn.transaction():
        await conn.execute(f"LOCK TABLE {connectors._MODELS['slack'].__tablename__} IN ACCESS EXCLUSIVE MODE")
        unknown, spent = await _unknown()
    assert unknown == {"slack", "listener", "zalo"}     # Telegram и Gmail прочитаны до срока
    assert spent < 3
    assert (await _unknown())[0] == set()     # оборванное чтение вернуло соединение в пул
