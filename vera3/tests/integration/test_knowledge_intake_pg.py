"""Очередь знаний на Postgres: проход архива, журнал изменений, замок, обрыв, закрытые источники, откат."""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import (
    DSN,
    MAILBOX,
    SECRET_TEXT,
    add_board,
    add_event,
    add_mailbox,
    forget_changes,
    knowledge_base,
    queue_rows,
)
from vera_shared.knowledge import intake_repo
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


async def test_the_archive_is_walked_in_portions_and_again_without_new_rows(db):
    for key in "abc":
        await add_event(db, key)
    await forget_changes(db)
    assert [(await run_pass(2)).archive for _ in range(3)] == [2, 1, 0]
    expected = [(key, 1, "new", "pending") for key in "abc"]
    assert await queue_rows(db) == expected
    await db.execute("DELETE FROM knowledge_cursors")
    report = await run_pass(10)
    assert report.archive == 3 and report.counts == {"unchanged": 3}
    assert await queue_rows(db) == expected


async def test_edits_hiding_and_deletion_of_old_events_are_seen(db):
    ids = {key: await add_event(db, key) for key in "abc"}
    await run_pass(10)
    assert await db.fetchval("SELECT count(*) FROM knowledge_changes") == 0
    await db.execute("UPDATE events SET content_text = 'Решили перенести встречу' WHERE id = $1", ids["a"])
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", ids["b"])
    await db.execute("DELETE FROM events WHERE id = $1", ids["c"])
    assert (await run_pass(10)).changes == 3
    assert [row[:3] for row in await queue_rows(db)] == [
        ("a", 1, "new"), ("a", 2, "changed"), ("b", 1, "new"), ("b", 2, "retracted"),
        ("c", 1, "new"), ("c", 2, "retracted")]
    await db.execute("UPDATE events SET triage_status = 'done' WHERE id = $1", ids["b"])
    await run_pass(10)
    assert ("b", 3, "new", "pending") in await queue_rows(db)


async def test_an_event_waits_for_the_end_of_triage(db):
    row = await add_event(db, "a", status="pending")
    assert await db.fetchval("SELECT count(*) FROM knowledge_changes") == 0
    await run_pass(10)
    assert await queue_rows(db) == []
    await db.execute("UPDATE events SET triage_status = 'processing' WHERE id = $1", row)
    await db.execute("UPDATE events SET triage_status = 'done', importance = 70 WHERE id = $1", row)
    await db.execute("UPDATE events SET project = 'other', importance = 71 WHERE id = $1", row)
    assert (await run_pass(10)).changes == 1
    assert await queue_rows(db) == [("a", 1, "new", "pending")]


async def test_a_slow_transaction_is_not_lost(db):
    import asyncpg
    slow = await asyncpg.connect(DSN)
    try:
        tr = slow.transaction()
        await tr.start()
        await add_event(slow, "slow")
        await add_event(db, "fast")
        await run_pass(10)
        await tr.commit()
        await run_pass(10)
    finally:
        await slow.close()
    assert [row[0] for row in await queue_rows(db)] == ["fast", "slow"]


async def test_one_worker_at_a_time(db):
    import asyncpg
    for key in "abcdef":
        await add_event(db, key)
    other = await asyncpg.connect(DSN)
    try:
        async with other.transaction():
            await other.execute("SELECT pg_advisory_xact_lock($1)", intake_repo.INTAKE_LOCK_KEY)
            assert await run_pass(10) is None
    finally:
        await other.close()
    await asyncio.gather(*(run_pass(2) for _ in range(6)))
    while (report := await run_pass(2)) and report.busy:
        pass
    assert await queue_rows(db) == [(key, 1, "new", "pending") for key in "abcdef"]
    await add_event(db, "g")
    assert await run_pass(2, pause_s=600) is None


async def test_a_crash_before_the_cursor_leaves_nothing(db, monkeypatch):
    await add_event(db, "a")

    async def crash(*_):
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(intake_repo, "save_archive", crash)
        with pytest.raises(RuntimeError):
            await run_pass(10)
    assert await queue_rows(db) == []
    assert await db.fetchval("SELECT count(*) FROM knowledge_events") == 0
    assert await db.fetchval("SELECT count(*) FROM knowledge_changes") == 1
    await run_pass(10)
    assert await queue_rows(db) == [("a", 1, "new", "pending")]


async def test_closed_sources_wait_and_retractions_pass(db):
    await add_mailbox(db)
    mail = await add_event(db, "m1", source="gmail", account=MAILBOX)
    await run_pass(10)
    await db.execute("UPDATE gmail_accounts SET needs_reauth = true")
    await add_event(db, "m2", source="gmail", account=MAILBOX)
    await add_event(db, "w", source="whatsapp", account="phone")
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", mail)
    await run_pass(10)
    before = [("m1", 1, "new", "pending"), ("m1", 2, "retracted", "pending")]
    assert await queue_rows(db) == before
    assert (await read_stats()).closed == {"gmail": 1, "whatsapp": 1}
    await db.execute("UPDATE gmail_accounts SET needs_reauth = false, is_active = false")
    await run_pass(10)
    assert await queue_rows(db) == before
    await db.execute("UPDATE gmail_accounts SET is_active = true")
    await run_pass(10)
    assert await queue_rows(db) == [*before, ("m2", 1, "new", "pending")]


async def test_one_active_board_does_not_open_the_others(db):
    await add_board(db, "on")
    await add_board(db, "off", active=False)
    for key, metadata in (("a", {"board_id": "on"}), ("b", {"board_id": "off"}), ("c", {"board_id": "new"}),
                          ("digest", {"kind": "due_digest"})):
        await add_event(db, key, source="trello", account="me", metadata=metadata)
    await run_pass(10)
    assert await queue_rows(db) == [("a", 1, "new", "pending")]
    assert (await read_stats()).closed == {"trello": 3}
    await db.execute("UPDATE trello_boards SET is_active = (board_id = 'off')")
    await run_pass(10)
    assert [row[0] for row in await queue_rows(db)] == ["a", "b"]


async def test_a_renamed_event_leaves_its_old_key(db):
    row = await add_event(db, "old")
    await run_pass(10)
    await db.execute("UPDATE events SET source_event_id = 'renamed' WHERE id = $1", row)
    await run_pass(10)
    assert await queue_rows(db) == [
        ("old", 1, "new", "pending"), ("old", 2, "retracted", "pending"), ("renamed", 1, "new", "pending")]


async def test_stats_have_numbers_only(db):
    await add_event(db, "a", account="somebody")
    await add_event(db, "b", "ок", account="somebody")
    await add_event(db, "c", source="gmail", account=MAILBOX)
    await run_pass(10)
    stats = await read_stats()
    assert {row[1:] for row in stats.groups} == {
        ("pending", "rules", "decision", 1), ("skipped", "drop", "ack", 1)}
    assert (stats.events, stats.archive_left, stats.changes, stats.facts) == (2, 0, 0, 0)
    shown = format_stats(stats)
    assert "gmail / 1" in shown
    assert not any(hidden in shown for hidden in (SECRET_TEXT, "somebody", MAILBOX))


async def test_prefilter_preserves_source_index_retry_and_live_ingest(db, monkeypatch):
    generic = await add_event(db, "noop", "Обычный разговор без решения")
    candidate = await add_event(db, "candidate")
    await forget_changes(db)

    async def crash(*_):
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(intake_repo, "save_archive", crash)
        with pytest.raises(RuntimeError):
            await run_pass(10)
    assert await db.fetchval("SELECT count(*) FROM knowledge_events") == 0
    report = await run_pass(10)
    assert report.counts == {"prefiltered": 1, "queued": 1}
    assert await queue_rows(db) == [("candidate", 1, "new", "pending")]
    assert await db.fetchval("SELECT count(*) FROM knowledge_events") == 2
    assert [tuple(r) for r in await db.fetch(
        "SELECT event_id, processed_seq FROM knowledge_events ORDER BY event_id")] == [
        ("candidate", 0), ("noop", -1)]
    assert await db.fetchval("SELECT content_text FROM events WHERE id = $1", generic) == (
        "Обычный разговор без решения")
    assert (await run_pass(10)).archive == 0

    # Legitimate ready transition/replay of exactly the same body with a newly available signal.
    await db.execute("UPDATE events SET triage_status = 'processing' WHERE id = $1", generic)
    await db.execute("""
        UPDATE events SET triage_status = 'done', triage_metadata =
            '{"signals":[{"type":"decision","summary":"Решили проверить"}]}'::jsonb
        WHERE id = $1""", generic)
    await run_pass(10)
    assert await queue_rows(db) == [
        ("candidate", 1, "new", "pending"), ("noop", 1, "new", "pending")]
    assert await db.fetchval("SELECT processed_seq FROM knowledge_events WHERE event_id = 'noop'") == 0
    await db.execute("DELETE FROM knowledge_cursors")
    assert (await run_pass(10)).counts == {"unchanged": 2}
    assert len(await queue_rows(db)) == 2

    # Existing source and audit survive; normal live edit and withdrawal still enqueue.
    await db.execute("UPDATE events SET content_text = 'Новое сообщение' WHERE id = $1", candidate)
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", generic)
    await run_pass(10)
    assert await queue_rows(db) == [
        ("candidate", 1, "new", "pending"), ("candidate", 2, "changed", "pending"),
        ("noop", 1, "new", "pending"), ("noop", 2, "retracted", "pending")]
    assert await db.fetchval("SELECT count(*) FROM events") == 2


async def test_prefilter_marker_ends_on_edit_or_withdrawal_without_late_candidate(db):
    changed = await add_event(db, "edit", "Обычный разговор без решения")
    hidden = await add_event(db, "hidden", "Обычный разговор без решения")
    # Both incoming journal entries are indexed first; the archive sees them unchanged.
    assert (await run_pass(10)).counts == {"prefiltered": 2, "unchanged": 2}
    assert await db.fetchval("SELECT count(*) FROM knowledge_events WHERE processed_seq = -1") == 2
    await db.execute("UPDATE events SET content_text = 'Решили перенести встречу' WHERE id = $1", changed)
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", hidden)
    await run_pass(10)
    assert await queue_rows(db) == [
        ("edit", 2, "changed", "pending"), ("hidden", 2, "retracted", "pending")]
    assert await db.fetchval("SELECT count(*) FROM knowledge_events WHERE processed_seq = 0") == 2
