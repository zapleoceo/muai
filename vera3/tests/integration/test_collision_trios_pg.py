"""Поиск дублей на живом Postgres: тройка с одним адресом или ником не становится парой."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collision_trios import (  # noqa: E402
    NON_ASCII_TRIOS,
    check_non_ascii_is_never_merged,
    check_trios_stay_whole,
)

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    from vera_shared.db.engine import close_engine, init_engine

    url = os.environ.get("TEST_DATABASE_URL",
                         "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
    monkeypatch.setenv("DATABASE_URL", url)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield
    await close_engine()


async def test_a_trio_never_looks_like_a_pair(pg_db):
    await check_trios_stay_whole()


@pytest.mark.parametrize("spellings", NON_ASCII_TRIOS)
async def test_non_ascii_keys_are_never_merged_without_a_person(pg_db, spellings):
    await check_non_ascii_is_never_merged(spellings)
