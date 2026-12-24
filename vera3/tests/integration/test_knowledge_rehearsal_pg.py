"""Репетиция наката 129 на Postgres: приём до, с журналом без обработчика, тень, откат, приём снова. Пределы и отказы."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
from knowledge_pg_kit import (
    DOWN,
    UP,
    add_event,
    break_journal,
    drain,
    knowledge_base,
    mend_journal,
    queue_rows,
    recover_journal,
    run_sql,
)
from vera_shared.knowledge import intake, journal
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.stats import format_stats, read_stats

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


async def _ingest(db: Any, prefix: str, count: int = 100) -> float:
    """→ p95 записи одного события, мс."""
    spent = []
    for number in range(count):
        started = time.perf_counter()
        await add_event(db, f"{prefix}{number}")
        spent.append((time.perf_counter() - started) * 1000)
    return sorted(spent)[int(count * 0.95) - 1]


async def _count(db: Any, table: str) -> int:
    return await db.fetchval(f"SELECT count(*) FROM {table}")


async def test_the_rehearsal(db):
    await run_sql(db, DOWN)
    before = await _ingest(db, "before")

    await run_sql(db, UP)
    with_journal = await _ingest(db, "journal")
    assert await _count(db, "knowledge_changes") == 100, "обработчик стоит, журнал растёт"

    await drain()
    assert await _count(db, "knowledge_changes") == 0
    assert await _count(db, "knowledge_queue") == 200
    assert (await read_stats()).missed == 0

    await run_sql(db, DOWN)
    after = await _ingest(db, "after")
    assert await _count(db, "events") == 300
    # Предел с большим запасом: общая машина CI. Рабочие числа — в docs/knowledge-wiki.md.
    assert max(with_journal, after) < before + 50, (before, with_journal, after)

    await run_sql(db, UP)
    await drain()
    assert await _count(db, "knowledge_queue") == 300


async def test_a_forgotten_journal_stops_growing_and_recovers(db):
    row = await add_event(db, "a")
    await run_pass(10)
    await db.execute("SELECT setval('knowledge_changes_id_seq', 200000)")
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", row)
    await add_event(db, "b")
    assert await _count(db, "knowledge_changes") == 0
    assert (await read_stats()).losses == 2
    assert (await run_pass(10)).lost == 2
    await add_event(db, "c")
    assert await _count(db, "knowledge_changes") == 1, "место снова есть"
    await recover_journal()
    assert [row[:3] for row in await queue_rows(db)] == [
        ("a", 1, "new"), ("a", 2, "retracted"), ("b", 1, "new"), ("c", 1, "new")]


async def test_a_failure_of_the_journal_and_its_counter_is_seen(db):
    row = await add_event(db, "a")
    await db.execute("SELECT nextval('knowledge_change_losses')")
    await db.execute("ALTER SEQUENCE knowledge_change_losses MINVALUE 0 MAXVALUE 1")
    await recover_journal()
    await break_journal(db)
    await db.execute("DELETE FROM events WHERE id = $1", row)
    stats = await read_stats()
    assert (stats.losses, stats.changes, stats.missed) == (1, 0, 1)
    assert "отозвано, но не замечено: 1" in format_stats(stats)
    report = await run_pass(10)
    assert (report.lost, report.journal_ok) == (0, False)
    await mend_journal(db)
    await recover_journal()
    assert (await run_pass(10)).journal_ok
    assert [item[:3] for item in await queue_rows(db)] == [("a", 1, "new"), ("a", 2, "retracted")]


@pytest.mark.parametrize(("batch", "portions"), [(10, [2, 2, 1]), (1, [1] * 5)])
async def test_lost_deletions_come_back_in_portions(db, monkeypatch, batch, portions):
    monkeypatch.setattr(journal, "REQUEUE_ROWS", 2)
    rows = [await add_event(db, f"e{n}") for n in range(5)]
    await run_pass(10)
    await db.execute("ALTER TABLE events DISABLE TRIGGER knowledge_event_removed")
    await db.execute("DELETE FROM events WHERE id = ANY($1::bigint[])", rows)
    await db.execute("ALTER TABLE events ENABLE TRIGGER knowledge_event_removed")
    await db.execute("SELECT nextval('knowledge_change_losses')")
    taken: list[int] = []
    for _ in range(100):  # восстановление ждёт и транзакций соседних тестов
        taken.append((await run_pass(batch)).changes)
        assert await _count(db, "knowledge_changes") <= 1
        if sum(taken) == 5:
            break
        await asyncio.sleep(0.1)
    assert [n for n in taken if n] == portions
    assert (await read_stats()).missed == 0


async def test_texts_are_parsed_off_the_event_loop(db, monkeypatch):
    threads: list[int] = []
    parse = intake.plan_batch

    def spy(*args: Any) -> Any:
        threads.append(threading.get_ident())
        return parse(*args)

    monkeypatch.setattr(intake, "plan_batch", spy)
    await add_event(db, "a")
    await run_pass(10)
    assert threads and threading.get_ident() not in threads
    assert await _count(db, "knowledge_queue") == 1


async def test_a_disabled_trigger_is_seen(db):
    await db.execute("ALTER TABLE events DISABLE TRIGGER knowledge_event_removed")
    assert not (await run_pass(10)).journal_ok
    stats = await read_stats()
    assert not stats.triggers and "НЕ РАБОТАЮТ" in format_stats(stats)


async def test_the_function_is_closed_and_an_open_schema_is_refused(db):
    row = await db.fetchrow(
        "SELECT prosecdef, proconfig, has_function_privilege('public', oid, 'EXECUTE') AS anyone"
        " FROM pg_proc WHERE proname = 'knowledge_change_enqueue'")
    assert row["prosecdef"] and not row["anyone"]
    assert "search_path=pg_catalog, pg_temp" in row["proconfig"]
    await run_sql(db, DOWN)
    await db.execute("GRANT CREATE ON SCHEMA public TO PUBLIC")
    try:
        with pytest.raises(asyncpg.PostgresError, match="PUBLIC"):
            await run_sql(db, UP)
        await db.execute("ROLLBACK")
        assert await db.fetchval("SELECT to_regclass('knowledge_queue')") is None
    finally:
        await db.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    await run_sql(db, UP)
