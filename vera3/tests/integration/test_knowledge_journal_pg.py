"""Триггеры миграции 129 на Postgres: запись событий не страдает, потеря журнала видна и восстанавливается."""
from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest
import pytest_asyncio
from knowledge_pg_kit import (
    DOWN,
    DSN,
    UP,
    add_event,
    knowledge_base,
    queue_rows,
    run_sql,
)
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.stats import format_stats, read_stats

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
WRITER = "knowledge_test_writer"


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


async def _write_everything(db: Any) -> None:
    """Вставка, правка, скрытие и удаление — все пути записи в events, на которых висят триггеры."""
    row = await add_event(db, "written")
    await db.execute("UPDATE events SET content_text = 'Правка' WHERE id = $1", row)
    assert await db.fetchval("SELECT content_text FROM events WHERE id = $1", row) == "Правка"
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", row)
    await db.execute("DELETE FROM events WHERE id = $1", row)
    assert await db.fetchval("SELECT count(*) FROM events WHERE id = $1", row) == 0


async def _changes(db: Any) -> int:
    return await db.fetchval("SELECT count(*) FROM knowledge_changes")


async def _losses(db: Any) -> int:
    return (await read_stats()).losses


async def _break(db: Any) -> None:
    await db.execute("ALTER TABLE knowledge_changes ADD CONSTRAINT broken CHECK (false) NOT VALID")


async def _mend(db: Any) -> None:
    await db.execute("ALTER TABLE knowledge_changes DROP CONSTRAINT broken")


async def _recover() -> None:
    """Перечитывание ждёт конца всех транзакций сервера, в том числе соседних тестов."""
    for _ in range(100):
        await run_pass(10)
        if not (await read_stats()).recovering:
            break
        await asyncio.sleep(0.1)
    while (report := await run_pass(10)) and report.busy:
        pass
    assert not (await read_stats()).recovering


async def test_events_are_written_with_the_triggers_on(db):
    await _write_everything(db)
    assert (await _changes(db), await _losses(db)) == (4, 0)


async def test_a_role_without_rights_to_the_journal_still_writes(db):
    async with db.transaction():
        await db.execute(f"CREATE ROLE {WRITER}")
        await db.execute(f"GRANT USAGE ON SCHEMA public TO {WRITER}")
        await db.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON events TO {WRITER}")
        await db.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {WRITER}")
        await db.execute(f"REVOKE ALL ON SEQUENCE knowledge_changes_id_seq, knowledge_change_losses FROM {WRITER}")
        await db.execute(f"SET LOCAL ROLE {WRITER}")
        await _write_everything(db)
        await db.execute("RESET ROLE")
        await db.execute(f"DROP OWNED BY {WRITER}")
        await db.execute(f"DROP ROLE {WRITER}")
    assert (await _changes(db), await _losses(db)) == (4, 0)


async def test_a_broken_journal_loses_no_event_and_is_noticed(db):
    ids = {key: await add_event(db, key) for key in "abc"}
    await run_pass(10)
    await _break(db)
    await db.execute("UPDATE events SET content_text = 'Решили иначе' WHERE id = $1", ids["a"])
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", ids["b"])
    await db.execute("DELETE FROM events WHERE id = $1", ids["c"])
    await add_event(db, "d")
    assert await db.fetchval("SELECT count(*) FROM events") == 3
    stats = await read_stats()
    assert (stats.losses, stats.recovering, stats.changes) == (4, True, 0)
    assert "потеряно записей журнала: 4" in format_stats(stats)
    await _mend(db)
    report = await run_pass(10)
    assert report.lost == 4
    await _recover()
    assert [row[:3] for row in await queue_rows(db)] == [
        ("a", 1, "new"), ("a", 2, "changed"), ("b", 1, "new"), ("b", 2, "retracted"),
        ("c", 1, "new"), ("c", 2, "retracted"), ("d", 1, "new")]
    assert (await run_pass(10)).lost == 0


async def test_a_loss_is_repaired_only_after_its_transaction(db):
    import asyncpg

    row = await add_event(db, "a")
    await run_pass(10)
    await _break(db)
    slow = await asyncpg.connect(DSN)
    try:
        tr = slow.transaction()
        await tr.start()
        await slow.execute("UPDATE events SET content_text = 'Решили иначе' WHERE id = $1", row)
        assert (await run_pass(10)).lost == 1
        await run_pass(10)
        assert (await read_stats()).recovering, "правка ещё не закоммичена, перечитывать рано"
        await tr.commit()
    finally:
        await slow.close()
    await _mend(db)
    await _recover()
    assert [row[:3] for row in await queue_rows(db)] == [("a", 1, "new"), ("a", 2, "changed")]


async def test_a_locked_journal_does_not_hold_the_writer(db):
    import asyncpg

    other = await asyncpg.connect(DSN)
    try:
        async with other.transaction():
            await other.execute("LOCK TABLE knowledge_changes IN ACCESS EXCLUSIVE MODE")
            await asyncio.wait_for(add_event(db, "a"), timeout=10)
    finally:
        await other.close()
    assert (await _changes(db), await _losses(db)) == (0, 1)


async def test_the_rollback_restores_events_and_the_migration_repeats(db):
    triggers = ("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'events'::regclass AND NOT tgisinternal")
    assert await db.fetchval(triggers) == 3
    await add_event(db, "kept")
    await run_pass(10)
    await run_sql(db, UP)
    assert await db.fetchval(triggers) == 3
    assert await queue_rows(db) == [("kept", 1, "new", "pending")], "повторный накат данные не трогает"

    await run_sql(db, DOWN)
    assert await db.fetchval(triggers) == 0
    left = ("SELECT count(*) FROM pg_class WHERE relname LIKE 'knowledge%' AND relnamespace = 'public'::regnamespace")
    assert await db.fetchval(left) == 0
    assert await db.fetchval("SELECT count(*) FROM pg_proc WHERE proname = 'knowledge_change_enqueue'") == 0
    await _write_everything(db)
    await run_sql(db, DOWN)

    await run_sql(db, UP)
    await _write_everything(db)
    assert await _changes(db) == 4
    while (await run_pass(10)).busy:
        pass
    assert await queue_rows(db) == [("kept", 1, "new", "pending")]
