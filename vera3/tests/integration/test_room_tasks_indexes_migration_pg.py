"""Миграция 134 на живом Postgres: индексы те же, что в ORM, планировщик их берёт, откат снимает."""
from __future__ import annotations

import os
import re
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from vera_shared.db.models_room import RoomTaskRow

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = URL.replace("+asyncpg", "")
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra" / "migrations"
UP = MIGRATIONS / "134_room_tasks_indexes.sql"
DOWN = MIGRATIONS / "rollback" / "134_room_tasks_indexes.down.sql"
NAMES = {index.name for index in RoomTaskRow.__table__.indexes}

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]

# Условия с параметрами, как их отправляет код: частичный индекс обязан к ним подойти.
QUERIES = {
    "ix_room_tasks_room_status": ("SELECT * FROM room_tasks WHERE room = $1 AND status = $2",
                                  ("main", "open")),
    "ix_room_tasks_holder": ("SELECT * FROM room_tasks WHERE lease_holder = $1", ("claude",)),
    "ix_room_tasks_project": ("SELECT * FROM room_tasks WHERE room = $1 AND project = $2",
                              ("main", "rare")),
    "ix_room_tasks_waiting_until": ("SELECT * FROM room_tasks WHERE waiting_until <= now()", ()),
}


@pytest_asyncio.fixture
async def conn(pg_schema_reset):
    engine = create_async_engine(URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
    await engine.dispose()
    db = await asyncpg.connect(DSN)
    await db.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version text PRIMARY KEY, applied_at timestamptz DEFAULT now(), note text)")
    yield db
    await db.close()


async def _run(db: asyncpg.Connection, path: Path) -> None:
    """По одной команде: CONCURRENTLY не идёт в общей транзакции."""
    sql = re.sub(r"^(--|\\).*$", "", path.read_text(encoding="utf-8"), flags=re.M)
    for statement in filter(None, (part.strip() for part in sql.split(";"))):
        await db.execute(statement)


async def _indexes(db: asyncpg.Connection) -> dict[str, str]:
    rows = await db.fetch("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'room_tasks'")
    return {r["indexname"]: r["indexdef"] for r in rows if r["indexname"] in NAMES}


async def test_134_matches_orm_and_rolls_back(conn):
    orm = await _indexes(conn)
    assert set(orm) == NAMES == set(QUERIES)
    await _run(conn, DOWN)
    assert await _indexes(conn) == {}
    await _run(conn, UP)
    await _run(conn, UP)  # повторный накат ничего не меняет
    assert await _indexes(conn) == orm


async def test_134_indexes_fit_the_queries(conn):
    await conn.execute("""
        INSERT INTO room_tasks (room, task_id, created_by, status, fencing_token, paths, refs, depends_on,
                                priority, auto_pickup, lease_holder, project, waiting_until)
        SELECT 'main', g::text, 'test', CASE WHEN g % 100 = 0 THEN 'open' ELSE 'done' END, 0, '[]', '[]', '[]',
               2, false, CASE WHEN g % 100 = 1 THEN 'claude' END, CASE WHEN g % 100 = 2 THEN 'rare' END,
               CASE WHEN g % 100 = 3 THEN now() - interval '1 hour' END
        FROM generate_series(1, 5000) g""")
    await conn.execute("ANALYZE room_tasks")
    for name, (sql, args) in QUERIES.items():
        plan = "\n".join(r[0] for r in await conn.fetch(f"EXPLAIN {sql}", *args))
        assert name in plan, plan
