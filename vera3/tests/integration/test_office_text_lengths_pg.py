"""Postgres migration preserves long task text and supports a non-destructive rollback."""
from __future__ import annotations

import asyncpg
import pytest
from sqlalchemy.exc import IntegrityError
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskRow

pytestmark = pytest.mark.asyncio
UP = "160_office_text_lengths.sql"
DOWN = "rollback/160_office_text_lengths.down.sql"


async def test_migration_accepts_long_text_and_rollback_preserves_it(pg_schema_reset):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as db:
        await pg_schema_reset(db)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
        await conn.execute(_sql(DOWN))
        async with get_session() as s:
            s.add(RoomTaskRow(room="main", task_id="short", created_by="claude", next_action="short"))
        with pytest.raises(IntegrityError, match="ck_room_tasks_next_action_len"):
            async with get_session() as s:
                s.add(RoomTaskRow(room="main", task_id="too-long", created_by="claude", next_action="я" * 30_000))
        await conn.execute(_sql(UP))
        await conn.execute(_sql(UP))
        async with get_session() as s:
            s.add(RoomTaskRow(room="main", task_id="long", created_by="claude", next_action="я" * 30_000))
        await conn.execute(_sql(DOWN))
        assert await conn.fetchval("SELECT next_action FROM room_tasks WHERE task_id = 'long'") == "я" * 30_000
        assert await conn.fetchval(
            "SELECT convalidated FROM pg_constraint WHERE conname = 'ck_room_tasks_next_action_len'") is False
        await conn.execute(_sql(UP))
    finally:
        await conn.close()
        await close_engine()
