"""chat_lines on live Postgres: supergroup ids beyond INTEGER still select the right chat."""
from __future__ import annotations

import os
from datetime import timedelta

import pytest
import pytest_asyncio
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://vera:test@localhost:5433/vera_test",
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)
SUPERGROUP = -1001234567890
NEIGHBOUR = -1001234567891
RAW = 1234567890  # the live path stores the supergroup by this raw id


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


@pytest.mark.asyncio
async def test_supergroup_ids_beyond_integer_pick_their_own_chat(pg_db):
    from vera_shared.db.models import EventRow
    from vera_shared.db.react_context import chat_lines

    now = utc_naive_now()
    async with pg_db() as db:
        rows = [EventRow(source="telegram", source_event_id=f"tg:{chat}:{n}",
                         content_text=f"head\n---\nsynthetic {chat} {n}",
                         occurred_at=now - timedelta(minutes=10 - n),
                         metadata_={"chat_id": chat, "chat_type": kind, "direction": "received",
                                    "author_label": "@x", "msg_id": n})
                for n, (chat, kind) in enumerate([(SUPERGROUP, None), (NEIGHBOUR, None),
                                                  (RAW, "user"), (RAW, "channel")])]
        db.add_all(rows)
        await db.flush()
        last = rows[-1].id
    lines = await chat_lines(SUPERGROUP, last)
    assert [line.text for line in lines] == [f"synthetic {SUPERGROUP} 0", f"synthetic {RAW} 3"]
    assert [line.text for line in await chat_lines(RAW, last)] == [f"synthetic {RAW} 2"]
    assert await chat_lines(NEIGHBOUR, last) == [
        type(lines[0])(own=False, author="@x", text=f"synthetic {NEIGHBOUR} 1")]
