"""Migration 160 on Postgres: old cards get an empty list, steps are written through the real update, the rollback drops the column."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
FOLDER = Path(__file__).resolve().parents[2] / "infra" / "migrations"
NAME = "160_room_task_steps"

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


async def _run(db, name: str) -> None:
    lines = (FOLDER / name).read_text(encoding="utf-8").splitlines()
    await db.execute("\n".join(line for line in lines if not line.startswith("\\")))


@pytest_asyncio.fixture
async def db(pg_schema_reset):
    import asyncpg
    from sqlalchemy.ext.asyncio import create_async_engine
    from vera_shared.db.engine import close_engine

    await close_engine()
    eng = create_async_engine(TEST_DB_URL)
    async with eng.begin() as conn:
        await pg_schema_reset(conn)
    await eng.dispose()
    conn = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", ""))
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                       "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())")
    await _run(conn, f"rollback/{NAME}.down.sql")
    yield conn
    await conn.execute("DELETE FROM schema_migrations WHERE version = $1", NAME)
    await conn.close()


async def _has_column(db) -> bool:
    return bool(await db.fetchval("SELECT count(*) FROM information_schema.columns"
                                  " WHERE table_name = 'room_tasks' AND column_name = 'steps'"))


async def test_old_cards_get_an_empty_list_and_the_rollback_drops_it(db):
    assert not await _has_column(db)
    await db.execute("INSERT INTO room_tasks (room, task_id, created_by, status, fencing_token, paths, priority,"
                     " refs, depends_on, auto_pickup) VALUES ('main', 'old', 'dot', 'open', 0, '[]', 2, '[]', '[]', FALSE)")
    await _run(db, f"{NAME}.sql")
    await _run(db, f"{NAME}.sql")  # повторный накат ничего не ломает
    assert await db.fetchval("SELECT steps::text FROM room_tasks WHERE task_id = 'old'") == "[]"
    assert await db.fetchval("SELECT count(*) FROM schema_migrations WHERE version = $1", NAME) == 1
    await _run(db, f"rollback/{NAME}.down.sql")
    assert not await _has_column(db)
    assert not await db.fetchval("SELECT count(*) FROM schema_migrations WHERE version = $1", NAME)


async def test_steps_are_stored_and_read_back_by_postgres(db):
    from vera_shared.db import engine
    from vera_shared.room import queue_list, tasks

    await _run(db, f"{NAME}.sql")
    await engine.init_engine(TEST_DB_URL)
    try:
        held = await tasks.claim(room="main", task_id="big", agent="claude", lease_seconds=900, title="Большая работа")
        token = held["fencing_token"]
        await tasks.update(room="main", task_id="big", agent="claude", fencing_token=token,
                           steps=["Колонка", {"text": "Пульт", "ref": "https://github.com/zapleoceo/muai/pull/7"}])
        ticked = await tasks.update(room="main", task_id="big", agent="claude", fencing_token=token, step_done=2)
        want = [{"text": "Колонка", "done": False},
                {"text": "Пульт", "done": True, "ref": "https://github.com/zapleoceo/muai/pull/7"}]
        assert ticked["steps"] == want
        [listed] = await queue_list.list_tasks(room="main", status=None, limit=9)
        assert listed["steps"] == want
        done = await tasks.release(room="main", task_id="big", agent="claude", fencing_token=token, status="done",
                                   owner_result="Колонка шагов добавлена в карточки Офиса.")
        assert done["status"] == "done" and done["steps"][0]["done"] is False
    finally:
        await engine.close_engine()
