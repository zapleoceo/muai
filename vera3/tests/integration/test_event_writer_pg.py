"""PostgreSQL: шесть входов записи в `events` через общий писатель.

NUL отвергает именно Postgres (`invalid byte sequence … 0x00`), поэтому общий
набор `tests/event_writer_cases.py` идёт и здесь: каждый вход несёт NUL во
всех своих полях и присылает событие дважды.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from event_writer_cases import CASES  # noqa: E402


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    target = make_url(url)
    assert target.host in ("localhost", "127.0.0.1")
    return url


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(CASES.values()), ids=list(CASES))
async def test_every_entry_point_writes_clean_and_once(pg_schema_reset, case):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await case()
    finally:
        await close_engine()
