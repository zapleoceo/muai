"""Migration 165 on Postgres: the brief of old cards is restored from the journal, links are found in JSONB, the rollback drops both."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
FOLDER = Path(__file__).resolve().parents[2] / "infra" / "migrations"
NAME = "165_room_task_brief_links"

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


async def _columns(db) -> int:
    return await db.fetchval("SELECT count(*) FROM information_schema.columns"
                             " WHERE table_name = 'room_tasks' AND column_name IN ('brief', 'links')")


async def _card(db, task_id: str, step: str | None) -> None:
    await db.execute("INSERT INTO room_tasks (room, task_id, created_by, status, fencing_token, paths, priority,"
                     " refs, depends_on, auto_pickup, next_action) VALUES ('main', $1, 'dot', 'open', 0, '[]', 2, '[]', '[]', FALSE, $2)",
                     task_id, step)


async def _event(db, task_id: str, agent: str, text: str | None, data: dict) -> None:
    await db.execute("INSERT INTO room_task_events (room, task_id, kind, agent, source_kind, text, data)"
                     " VALUES ('main', $1, 'metadata_updated', $2, 'service', $3, $4)", task_id, agent, text, json.dumps(data))


async def test_brief_is_restored_and_the_rollback_drops_the_columns(db):
    assert await _columns(db) == 0
    released = "Код этой карточки уже выпущен: PR. Закончи остаток.\n\nПрежнее задание, только для сверки критериев:\nСделать\n\nхорошо"
    for task_id, step in (("plain", "Поручение"), ("edited", "Дождаться CI"), ("released", released), ("long", "Начало…"), ("empty", None)):
        await _card(db, task_id, step)
    await _event(db, "edited", "claude", None, {"before": {"next_action": "Первое ТЗ"}})
    await _event(db, "edited", "claude", None, {"before": {"next_action": "Второй шаг"}})
    await _event(db, "long", "office_dashboard", "Полное ТЗ", {"action": "full_brief"})
    await _run(db, f"{NAME}.sql")
    await db.execute("UPDATE room_tasks SET brief = 'Новое ТЗ' WHERE task_id = 'plain'")
    await _run(db, f"{NAME}.sql")  # повторный накат ТЗ не меняет
    found = dict(await db.fetch("SELECT task_id, brief FROM room_tasks"))
    assert found == {"plain": "Новое ТЗ", "edited": "Первое ТЗ", "released": "Сделать\n\nхорошо", "long": "Полное ТЗ", "empty": None}
    assert await db.fetchval("SELECT count(*) FROM room_tasks WHERE links = '[]'") == 5
    await _run(db, f"rollback/{NAME}.down.sql")
    assert await _columns(db) == 0


async def test_links_are_found_from_the_other_card(db):
    from dashboard.console import areas, card_links
    from vera_shared.db import engine
    from vera_shared.db.models_room import RoomTaskRow

    await _run(db, f"{NAME}.sql")
    for task_id in ("one", "two", "three"):
        await _card(db, task_id, None)
    await db.execute("""UPDATE room_tasks SET links = '[{"task_id": "two", "kind": "duplicate"}, {"task_id": "three", "kind": "related"}]'
                        WHERE task_id = 'one'""")
    await engine.init_engine(TEST_DB_URL)
    try:
        async with engine.get_session() as s:
            async def seen(task_id: str) -> list[tuple[str, str]]:
                row = await s.get(RoomTaskRow, ("main", task_id))
                return [(card.task_id, card.relation) for card in await card_links.linked_cards(s, row, areas.load_rules())]

            assert await seen("one") == [("three", "related"), ("two", "duplicate")]
            assert await seen("two") == [("one", "duplicated_by")]
            assert await seen("three") == [("one", "related")]
    finally:
        await engine.close_engine()
