"""Чтение личного WhatsApp на Postgres: группировка по ключам JSON и страницы истории."""
from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from test_whatsapp_send import GROUP, MINE, MSG, OTHER, PEER, message
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.events import whatsapp

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS") or not os.environ.get("TEST_DATABASE_URL"),
                       reason="requires isolated PostgreSQL test database"),
]


@pytest_asyncio.fixture
async def pg(pg_schema_reset) -> AsyncIterator[None]:
    await close_engine()
    engine = await init_engine(os.environ["TEST_DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await pg_schema_reset(conn)
        yield
    finally:
        await close_engine()


async def test_chats_and_history(pg: None) -> None:
    await message(MINE, PEER, MSG, "первое", 30, title="Лан")
    await message(MINE, PEER, "M2", "второе", 20, mine=True)
    await message(MINE, GROUP, "G1", "в группе", 10, group=True, title="Соседи")
    await message(OTHER, PEER, "M9", "другой", 5, title="Лан")
    found = await whatsapp.chats(account=MINE, query=None, limit=10, offset=0)
    assert [(c["chat_id"], c["title"], c["messages"]) for c in found] == [(GROUP, "Соседи", 1), (PEER, "Лан", 2)]
    assert len(await whatsapp.chats(account=None, query="лан", limit=10, offset=0)) == 2
    newest = await whatsapp.message(MINE, PEER, "M2")
    older = await whatsapp.history(MINE, PEER, limit=10, before=newest)
    assert [whatsapp.body_of(e) for e in older] == ["первое"]
    assert await whatsapp.chat_known(MINE, PEER) and not await whatsapp.chat_known(OTHER, GROUP)
