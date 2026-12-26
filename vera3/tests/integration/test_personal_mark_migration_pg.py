"""Migration 124 on Postgres: the backfill repeats the old project rule and keeps later decisions."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
FOLDER = Path(__file__).resolve().parents[2] / "infra" / "migrations"
PROJECTS = {"en": "personal", "ru": " Личное ", "caps": "СЕМЬЯ", "family": "Family", "work": "Vera", "none": None}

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
    from vera_shared.db import models_inbox  # noqa: F401
    from vera_shared.db.engine import close_engine

    await close_engine()
    eng = create_async_engine(TEST_DB_URL)
    async with eng.begin() as conn:
        await pg_schema_reset(conn)
    await eng.dispose()
    conn = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", ""))
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                       "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())")
    await _run(conn, "rollback/124_personal_mark.down.sql")
    yield conn
    await conn.execute("DELETE FROM schema_migrations WHERE version = '124_personal_mark'")
    await conn.close()


async def _marks(db, table: str, key: str) -> dict:
    return {row[key]: row["personal"] for row in await db.fetch(f"SELECT {key}, personal FROM {table}")}


async def test_backfill_is_the_old_rule_and_runs_again_safely(db):
    for key, project in PROJECTS.items():
        await db.execute(
            "INSERT INTO room_tasks (room, task_id, created_by, status, fencing_token, paths, priority,"
            " refs, depends_on, auto_pickup, project)"
            " VALUES ('main', $1, 'dot', 'open', 0, '[]', 2, '[]', '[]', FALSE, $2)", key, project)
    for ref, task, receipt in (("1", "en", None), ("2", "work", None), ("3", None, '{"project": "family"}')):
        await db.execute("INSERT INTO inbox_items (source_kind, source_ref, status, steps, task_id, kv_receipt)"
                         " VALUES ('event', $1, 'new', '[]', $2, $3)", ref, task, receipt)
    await _run(db, "124_personal_mark.sql")
    marks = await _marks(db, "room_tasks", "task_id")
    # The case of Cyrillic depends on the locale of the database. The names are stored as «Семья».
    marks.pop("caps")
    assert marks == {"en": True, "ru": True, "family": True, "work": False, "none": False}
    assert await _marks(db, "inbox_items", "source_ref") == {"1": True, "2": None, "3": True}
    await db.execute("UPDATE room_tasks SET personal = FALSE WHERE task_id = 'en'")
    await db.execute("UPDATE room_tasks SET personal = NULL WHERE task_id = 'family'")
    await _run(db, "124_personal_mark.sql")
    marks = await _marks(db, "room_tasks", "task_id")
    assert marks["en"] is False and marks["family"] is True
    await _run(db, "rollback/124_personal_mark.down.sql")
    assert not await db.fetchval("SELECT count(*) FROM information_schema.columns"
                                 " WHERE table_name IN ('room_tasks', 'inbox_items') AND column_name = 'personal'")


async def test_an_ordinary_reader_is_filtered_by_postgres_too(db):
    from vera_shared.db import engine
    from vera_shared.room import privacy, queue_list, task_inventory, tasks

    await _run(db, "124_personal_mark.sql")
    await engine.init_engine(TEST_DB_URL)
    try:
        for key, project in (("closed", "personal"), ("open", "Vera")):
            await tasks.open_task(room="main", task_id=key, agent="dot", title=key, paths=None, project=project)
        await db.execute("UPDATE room_tasks SET personal = NULL WHERE task_id = 'closed'")
        with privacy.reading_as(False):
            assert [row["task_id"] for row in await queue_list.list_tasks(room="main", status=None, limit=9)] == ["open"]
            assert (await task_inventory.page(room="main", limit=9))["expected_count"] == 1
        assert (await task_inventory.page(room="main", limit=9))["expected_count"] == 2
    finally:
        await engine.close_engine()
