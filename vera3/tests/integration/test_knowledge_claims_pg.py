"""Выдача строк очереди знаний на Postgres: два обработчика, метка выдачи, повтор, закрытый источник, доступ."""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import MAILBOX, add_event, add_mailbox, knowledge_base
from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.origins import readable_rows
from vera_shared.knowledge.processing import (
    Claimed,
    claim_items,
    fail_item,
    finish_item,
)
from vera_shared.knowledge.queue import QueueStatus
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


async def test_a_stale_worker_cannot_close_a_row_given_to_another(db):
    await add_event(db, "a")
    await run_pass(10)
    stale = (await claim_items(10))[0]
    await db.execute("UPDATE knowledge_queue SET started_at = started_at - interval '1 hour'")
    fresh = (await claim_items(10))[0]
    assert fresh.key == stale.key and fresh.lease != stale.lease
    assert not await finish_item(stale, [_fact(stale, "late")])
    assert await fail_item(stale, "timeout") is None
    assert await _facts(db) == []
    assert await db.fetchval("SELECT attempts FROM knowledge_queue WHERE status = 'processing'") == 0
    assert await finish_item(fresh, [_fact(fresh)])
    assert await fail_item(fresh, "timeout") is None
    assert await _facts(db) == [("place", 1, "v", "proposed", True)]


async def test_a_source_closed_while_processed_gives_no_facts(db):
    await add_mailbox(db)
    await add_event(db, "m", source="gmail", account=MAILBOX)
    await run_pass(10)
    item = (await claim_items(10))[0]
    await db.execute("UPDATE gmail_accounts SET needs_reauth = true")
    assert not await finish_item(item, [_fact(item)])
    assert await _facts(db) == []
    assert await db.fetchval("SELECT outcome FROM knowledge_queue") == "source_closed"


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
