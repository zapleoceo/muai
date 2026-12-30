"""Запросы Zalo на PostgreSQL: группировка JSON и изоляция курсора."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from test_zalo_read import ACCOUNT, OTHER, seed
from test_zalo_send_pg import sqlite_db as _postgres_database
from vera_shared.events import zalo

sqlite_db = _postgres_database

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RUN_INTEGRATION_TESTS") or not os.environ.get("TEST_DATABASE_URL"),
        reason="requires isolated PostgreSQL test database",
    ),
]


async def test_stored_chats_and_scoped_cursor(sqlite_db):
    await seed()
    chats = await zalo.chats(account=ACCOUNT, query=None, limit=20, offset=0)
    assert {(row["kind"], row["messages"]) for row in chats} == {("private", 2), ("group", 1)}
    assert await zalo.chats(account=ACCOUNT, query="%", limit=20, offset=0) == []
    assert len(await zalo.chats(account=OTHER, query="Other", limit=20, offset=0)) == 1
    scope = {"account": ACCOUNT, "kind": "private", "chat_id": "202", "limit": 20}
    assert [row.id for row in await zalo.history(**scope, before_id=None)] == [2, 1]
    assert [row.id for row in await zalo.history(**scope, before_id=2)] == [1]
    with pytest.raises(LookupError, match="cursor_not_found_in_chat"):
        await zalo.history(**scope, before_id=3)
