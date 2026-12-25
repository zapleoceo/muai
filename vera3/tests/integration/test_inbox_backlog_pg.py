"""PostgreSQL: the narrow candidates and the links checked as a set give the previous selection."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inbox_backlog_matrix as matrix  # noqa: E402


@pytest_asyncio.fixture
async def schema(pg_schema_reset):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    await close_engine()
    engine = await init_engine(url)
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        yield
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_the_selection_is_the_same_on_postgres(schema, monkeypatch):
    await matrix.check_links(await matrix.check_same_selection(monkeypatch))
