# ruff: noqa: E402, F403
"""DLV-12 on PostgreSQL: the same tests of one rule for answers of agents and of the owner."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

# The bot and the Pult read them on import. The same values as in tests/unit/conftest.py.
for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from test_one_answer_rule import *
from test_one_answer_ways import *
from vera_shared.db.engine import close_engine, get_session, init_engine

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not URL, reason="requires local PostgreSQL test database")]


@pytest_asyncio.fixture
async def sqlite_db(monkeypatch, pg_schema_reset):
    """The tests take the database by this name. Here it is PostgreSQL."""
    await close_engine()
    engine = await init_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    monkeypatch.setenv("PM_ENGINE", "off")
    yield get_session
    await close_engine()


async def test_the_database_is_postgresql(sqlite_db):
    async with get_session() as db:
        assert db.get_bind().dialect.name == "postgresql"
