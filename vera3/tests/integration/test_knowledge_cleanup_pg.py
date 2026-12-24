"""Уборка очереди знаний на Postgres: сроки, порции, замок и отсутствие повторов после неё."""
from __future__ import annotations

import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import DSN, add_event, drain, knowledge_base, queue_rows
from vera_shared.knowledge import intake_repo
from vera_shared.knowledge.cleanup import drop_expired
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.processing import claim_items, finish_item
from vera_shared.knowledge.queue import Change
from vera_shared.knowledge.stats import read_stats

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


async def age(db, key: str, status: str, days: int) -> None:
    await db.execute(
        "UPDATE knowledge_queue q SET status = $2,"
        " updated_at = (now() AT TIME ZONE 'UTC') - make_interval(days => $3),"
        " created_at = (now() AT TIME ZONE 'UTC') - interval '90 days'"
        " FROM knowledge_events e WHERE e.event_key = q.event_key AND e.event_id = $1", key, status, days)


async def fill(db, rows: dict[str, tuple[str, int]]) -> None:
    for key in rows:
        await add_event(db, key)
    await drain()
    for key, (status, days) in rows.items():
        await age(db, key, status, days)


async def test_only_expired_skipped_and_done_rows_go(db):
    await fill(db, {"skip-old": ("skipped", 15), "skip-new": ("skipped", 13),
                    "done-old": ("done", 31), "done-new": ("done", 29),
                    "failed": ("failed", 80), "pending": ("pending", 80), "processing": ("processing", 80)})
    assert await drop_expired(100) == 2
    assert [row[0] for row in await queue_rows(db)] == ["done-new", "failed", "pending", "processing", "skip-new"]
    assert await db.fetchval("SELECT count(*) FROM knowledge_events") == 7


async def test_a_dropped_row_does_not_come_back(db):
    await fill(db, {"a": ("skipped", 15)})
    assert await drop_expired(100) == 1
    await db.execute("DELETE FROM knowledge_cursors WHERE name = 'archive'")
    assert (await run_pass(10)).counts == {"unchanged": 1}
    assert await queue_rows(db) == []
    await db.execute("UPDATE events SET content_text = 'Решили перенести встречу' WHERE source_event_id = 'a'")
    await run_pass(10)
    assert await queue_rows(db) == [("a", 2, "changed", "pending")]


async def _done_row_with_a_fact_is_dropped(db) -> int:
    row = await add_event(db, "a")
    await run_pass(10)
    item, = await claim_items(10)
    assert await finish_item(item, [Fact("person:1", "place", "old", "author", item.mutation.ref)])
    await age(db, "a", "done", 31)
    assert await drop_expired(100) == 1
    assert await queue_rows(db) == []
    assert await _facts(db) == [(1, "old", "proposed", True)]
    assert [tuple(r) for r in await db.fetch("SELECT seq, processed_seq, retracted FROM knowledge_events")] == [
        (1, 1, False)]
    return row


async def _facts(db) -> list[tuple]:
    return [tuple(r) for r in await db.fetch(
        "SELECT version, value, status, current FROM knowledge_facts ORDER BY version")]


@pytest.mark.parametrize("withdraw", ["UPDATE events SET triage_status = 'hidden' WHERE id = $1",
                                      "DELETE FROM events WHERE id = $1"])
async def test_a_fact_outlives_its_row_and_is_still_retracted(db, withdraw):
    row = await _done_row_with_a_fact_is_dropped(db)
    await db.execute(withdraw, row)
    await run_pass(10)
    assert await queue_rows(db) == [("a", 2, "retracted", "pending")]
    item, = await claim_items(10)
    assert item.mutation.change is Change.RETRACTED and await finish_item(item)
    assert await _facts(db) == [(1, "old", "proposed", False), (2, "old", "retracted", True)]


async def test_a_new_revision_after_cleanup_replaces_the_fact(db):
    row = await _done_row_with_a_fact_is_dropped(db)
    await db.execute("UPDATE events SET content_text = 'Решили перенести встречу' WHERE id = $1", row)
    await run_pass(10)
    assert await queue_rows(db) == [("a", 2, "changed", "pending")]
    item, = await claim_items(10)
    assert await finish_item(item, [Fact("person:1", "place", "new", "author", item.mutation.ref)])
    assert await _facts(db) == [(1, "old", "superseded", False), (2, "new", "proposed", True)]


async def test_portions_run_until_nothing_is_left_and_then_wait(db):
    await fill(db, {key: ("skipped", 15) for key in "abc"})
    assert [await drop_expired(2) for _ in range(2)] == [2, 1]
    await fill(db, {"d": ("skipped", 15)})
    assert await drop_expired(2) == 0
    await db.execute("UPDATE knowledge_cursors SET updated_at = updated_at - interval '61 minutes'"
                     " WHERE name = 'cleanup'")
    assert await drop_expired(2) == 1
    assert (await read_stats()).archive_left == 0


async def test_it_yields_to_a_running_pass_and_to_a_busy_row(db):
    import asyncpg
    await fill(db, {"a": ("skipped", 15), "b": ("skipped", 15)})
    other = await asyncpg.connect(DSN)
    try:
        async with other.transaction():
            await other.execute("SELECT pg_advisory_xact_lock($1)", intake_repo.INTAKE_LOCK_KEY)
            assert await drop_expired(10) == 0
        async with other.transaction():
            await other.execute("SELECT 1 FROM knowledge_queue q JOIN knowledge_events e USING (event_key)"
                                " WHERE e.event_id = 'a' FOR UPDATE OF q")
            assert await drop_expired(10) == 1
    finally:
        await other.close()
    assert [row[0] for row in await queue_rows(db)] == ["a"]
