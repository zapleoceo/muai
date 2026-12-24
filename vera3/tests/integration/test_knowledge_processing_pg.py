"""Обработка очереди знаний на Postgres: порядок, след отзыва, обрыв, два обработчика, доступ."""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import MAILBOX, add_event, add_mailbox, knowledge_base, queue_rows
from vera_shared.db.engine import get_session
from vera_shared.knowledge import processing
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.facts import Fact, evidence_of
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.origins import readable_rows
from vera_shared.knowledge.processing import (
    Claimed,
    claim_items,
    fail_item,
    finish_item,
)
from vera_shared.knowledge.queue import Change, QueueStatus
from vera_shared.knowledge.scope import Reader

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


def _fact(item: Claimed, value: str = "v", attribute: str = "place", **extra) -> Fact:
    return Fact("person:1", attribute, value, "author", item.mutation.ref, **extra)


async def _facts(db) -> list[tuple]:
    return [tuple(row) for row in await db.fetch(
        "SELECT attribute, version, value, status, current FROM knowledge_facts ORDER BY attribute, version")]


async def _edit(db, row: int, text: str) -> None:
    await db.execute("UPDATE events SET content_text = $2 WHERE id = $1", row, text)


async def _by_seq() -> dict[int, Claimed]:
    return {item.mutation.seq: item for item in await claim_items(10)}


async def test_the_newer_revision_wins_in_any_order(db):
    row = await add_event(db, "a")
    await run_pass(10)
    await _edit(db, row, "Другой текст того же события")
    await run_pass(10)
    items = await _by_seq()
    assert await finish_item(items[2], [_fact(items[2], "new")])
    assert not await finish_item(items[1], [_fact(items[1], "old")])
    assert await _facts(db) == [("place", 1, "new", "proposed", True)]
    assert await db.fetchval("SELECT processed_seq FROM knowledge_events") == 2
    assert [status for *_, status in await queue_rows(db)] == ["skipped", "done"]


async def test_a_retraction_before_processing_leaves_a_tombstone(db):
    row = await add_event(db, "a")
    await run_pass(10)
    await db.execute("DELETE FROM events WHERE id = $1", row)
    await run_pass(10)
    items = await _by_seq()
    assert items.keys() == {2}, "удалённое событие не выдаётся, отзыв выдаётся"
    assert items[2].mutation.change is Change.RETRACTED
    assert await finish_item(items[2])
    assert await claim_items(10) == []
    assert [status for *_, status in await queue_rows(db)] == ["skipped", "done"]
    assert await _facts(db) == []
    assert await db.fetchval("SELECT processed_seq FROM knowledge_events") == 2


async def test_an_event_hidden_while_processed_gives_no_facts(db):
    row = await add_event(db, "a")
    await run_pass(10)
    item = (await claim_items(10))[0]
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", row)
    assert not await finish_item(item, [_fact(item)])
    await run_pass(10)
    await db.execute("UPDATE knowledge_queue SET status = 'processing' WHERE seq = 1")
    assert not await finish_item(item, [_fact(item)])
    assert await _facts(db) == []
    assert (await queue_rows(db))[0] == ("a", 1, "new", "skipped")


async def test_a_change_while_processed_keeps_the_history(db):
    row = await add_event(db, "a")
    await run_pass(10)
    first = (await claim_items(10))[0]
    await _edit(db, row, "Правка во время обработки")
    await run_pass(10)
    assert await finish_item(first, [_fact(first, "one"), _fact(first, "x", "extra")])
    second = (await claim_items(10))[0]
    assert await finish_item(second, [_fact(second, "two", unit="м")])
    assert await _facts(db) == [
        ("extra", 1, "x", "proposed", False), ("extra", 2, "x", "superseded", True),
        ("place", 1, "one", "superseded", False), ("place", 2, "two", "proposed", True)]
    assert await db.fetchval("SELECT unit FROM knowledge_facts WHERE attribute = 'place' AND current") == "м"


async def test_a_retraction_removes_derived_facts_too(db):
    base_row = await add_event(db, "a")
    await add_event(db, "b")
    await run_pass(10)
    items = {item.mutation.ref.event_id: item for item in await claim_items(10)}
    base = _fact(items["a"])
    await finish_item(items["a"], [base])
    await finish_item(items["b"], [_fact(items["b"], attribute="derived", derived_from=(evidence_of(base),)),
                                   _fact(items["b"], attribute="own")])
    await db.execute("DELETE FROM events WHERE id = $1", base_row)
    await run_pass(10)
    assert await finish_item((await claim_items(10))[0])
    live = {row[0]: row[3] for row in await _facts(db) if row[4]}
    assert live == {"place": "retracted", "derived": "retracted", "own": "proposed"}


async def test_a_crash_between_facts_and_seq_leaves_neither(db, monkeypatch):
    await add_event(db, "a")
    await run_pass(10)
    item = (await claim_items(10))[0]

    async def crash(*_):
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(processing, "_close", crash)
        with pytest.raises(RuntimeError):
            await finish_item(item, [_fact(item)])
    assert await _facts(db) == []
    assert await db.fetchval("SELECT processed_seq FROM knowledge_events") == 0
    assert await claim_items(10) == [], "строка занята, пока обработчик не признан потерянным"
    await db.execute("UPDATE knowledge_queue SET started_at = started_at - interval '1 hour'")
    again = (await claim_items(10))[0]
    assert await finish_item(again, [_fact(again)])
    assert not await finish_item(item, [_fact(item, "late")])
    assert await _facts(db) == [("place", 1, "v", "proposed", True)]


async def test_two_workers_never_share_a_row(db):
    for key in "abcdef":
        await add_event(db, key)
    await run_pass(10)
    portions = await asyncio.gather(claim_items(3), claim_items(3))
    keys = [item.key for portion in portions for item in portion]
    assert len(keys) == len(set(keys)) == 6


async def test_a_failure_is_retried_later(db):
    await add_event(db, "a")
    await run_pass(10)
    item = (await claim_items(10))[0]
    assert await fail_item(item, "timeout") is QueueStatus.PENDING
    assert await claim_items(10) == []
    row = await db.fetchrow("SELECT attempts, outcome, retry_at > created_at AS later FROM knowledge_queue")
    assert tuple(row) == (1, "timeout", True)


async def test_a_source_closed_after_queueing_is_not_given_out(db):
    await add_mailbox(db)
    await add_event(db, "m", source="gmail", account=MAILBOX)
    await add_event(db, "own")
    await run_pass(10)
    await db.execute("UPDATE gmail_accounts SET is_active = false")
    assert [item.mutation.ref.event_id for item in await claim_items(10)] == ["own"]
    assert await db.fetchval("SELECT attempts FROM knowledge_queue WHERE outcome = 'source_closed'") == 0


async def test_scope_follows_the_source_and_the_personal_mark(db):
    work = "somebody@itstep.org"
    for email in (work, MAILBOX):
        await add_mailbox(db, email)
    rows = {name: await add_event(db, name, source="gmail", account=account, project=project)
            for name, account, project in (
                ("cleared", work, "itstep"), ("unmarked", work, "itstep"), ("marked", work, "itstep"),
                ("family", work, "family"), ("home", MAILBOX, "other"))}
    rows["foreign"] = await add_event(db, "foreign", source="unknown", account=work)
    for name, mark in (("cleared", False), ("marked", True), ("family", False), ("home", False)):
        await db.execute("INSERT INTO inbox_items (source_kind, source_ref, status, steps, personal)"
                         " VALUES ('event', $1, 'new', '[]', $2)", str(rows[name]), mark)
    accounts = await load_accounts()

    async def visible(reader: Reader) -> set[str]:
        async with get_session() as s:
            found = await readable_rows(s, rows.values(), reader, accounts)
        return {name for name, row in rows.items() if row in found}

    assert await visible(Reader.WORK) == {"cleared"}
    assert await visible(Reader.OWNER) == rows.keys() - {"foreign"}
    assert await visible(Reader.PERSONAL_AGENT) == rows.keys() - {"foreign"}
    assert await visible(Reader.DEVELOPER) == await visible(Reader.UNKNOWN) == set()
