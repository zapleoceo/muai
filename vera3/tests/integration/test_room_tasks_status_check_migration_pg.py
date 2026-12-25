"""PostgreSQL: миграция 149. Статус карточки ограничен пятью значениями, накат ничего не меняет в данных."""
from __future__ import annotations

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.task_status import STATUSES

pytestmark = pytest.mark.asyncio
UP, DOWN = "149_room_tasks_status_check.sql", "rollback/149_room_tasks_status_check.down.sql"
VALID = "SELECT convalidated FROM pg_constraint WHERE conname = 'ck_room_tasks_status'"


@pytest_asyncio.fixture
async def conn(pg_schema_reset):
    """База до миграции: таблицы есть, ограничения нет."""
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as db:
        await pg_schema_reset(db)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
    await conn.execute(_sql(DOWN))
    yield conn
    await conn.close()
    await close_engine()


async def _card(status: str) -> None:
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id=status, created_by="claude", status=status, paths=[]))


async def test_only_the_five_statuses_are_accepted(conn):
    for status in STATUSES:
        await _card(status)
    await conn.execute(_sql(UP))
    await conn.execute(_sql(UP))  # повтор ничего не меняет
    assert await conn.fetchval(VALID) is True
    with pytest.raises(IntegrityError, match="ck_room_tasks_status"):
        await _card("paused")
    await conn.execute(_sql(DOWN))
    await _card("paused")


async def test_an_unknown_status_stops_the_migration_and_stays(conn):
    await _card("paused")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(_sql(UP))
    assert await conn.fetchval(VALID) is False
    assert await conn.fetchval("SELECT status FROM room_tasks") == "paused"
