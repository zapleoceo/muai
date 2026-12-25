"""Разбор фактов на Postgres: настоящая одновременность в обе стороны, дата начала, путь строки. Модель поддельная."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from knowledge_pg_kit import (
    DSN,
    FACTS_INDEX,
    add_event,
    knowledge_base,
    queue_rows,
    run_sql,
)
from vera_shared.knowledge import facts_worker
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.facts_worker import run_facts
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.processing import (
    Claimed,
    claim_items,
    finish_item,
    postpone_item,
)
from vera_shared.knowledge.queue import Change

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
DECISION = "Решили сменить поставщика"
SIGNALS = json.dumps({"signals": [{"type": "decision", "summary": "Новый поставщик"}]}, ensure_ascii=False)


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        await run_sql(conn, FACTS_INDEX)
        monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
        monkeypatch.setenv("KNOWLEDGE_FACTS", "rules")
        monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", (datetime.now() - timedelta(days=2)).isoformat())
        yield conn


async def _forbidden(*_):
    raise AssertionError("model asked")


async def _decision(db, key: str, text: str = DECISION, project: str | None = "veranda") -> int:
    row = await add_event(db, key, text, project=project)
    await db.execute("UPDATE events SET triage_metadata = $2::jsonb WHERE id = $1", row, SIGNALS)
    return row


async def _facts(db) -> list[tuple]:
    return [tuple(row) for row in await db.fetch(
        "SELECT entity_id, attribute, value, status, current FROM knowledge_facts ORDER BY attribute, version")]


def _fact(item: Claimed, value: str) -> Fact:
    return Fact("person:1", "place", value, "author", item.mutation.ref)


async def _together(db, first, second) -> tuple:
    """Обе транзакции стоят на одной строке события, `first` встал раньше. → итоги обеих."""
    holder = await asyncpg.connect(DSN)

    async def waiting(count: int) -> None:
        for _ in range(200):
            if await db.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                                 " AND wait_event_type = 'Lock'") >= count:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("транзакции не встретились")

    try:
        tr = holder.transaction()
        await tr.start()
        await holder.execute("SELECT 1 FROM knowledge_events FOR UPDATE")
        tasks = [asyncio.create_task(first)]
        await waiting(1)
        tasks.append(asyncio.create_task(second))
        await waiting(2)
        await tr.commit()
        return tuple(await asyncio.wait_for(asyncio.gather(*tasks), timeout=20))
    finally:
        await holder.close()


async def _two_revisions(db, change: str) -> tuple[Claimed, Claimed]:
    row = await add_event(db, "a", DECISION)
    await run_pass(10)
    old = (await claim_items(10))[0]
    await db.execute(change, row)
    await run_pass(10)
    return old, (await claim_items(10))[0]


@pytest.mark.parametrize("newer_first", [True, False])
async def test_two_revisions_finished_at_once_leave_only_the_newer(db, newer_first):
    old, new = await _two_revisions(db, "UPDATE events SET content_text = 'Решили остаться' WHERE id = $1")
    late, fresh = finish_item(old, [_fact(old, "old")]), finish_item(new, [_fact(new, "new")])
    result = await (_together(db, fresh, late) if newer_first else _together(db, late, fresh))
    assert result == ((True, False) if newer_first else (False, True))
    assert [row[2:] for row in await _facts(db)] == [("new", "proposed", True)]
    assert await db.fetchval("SELECT processed_seq FROM knowledge_events") == new.mutation.seq == 2
    assert [status for *_, status in await queue_rows(db)] == ["skipped", "done"]


@pytest.mark.parametrize("retraction_first", [True, False])
async def test_a_retraction_and_facts_finished_at_once_leave_no_live_fact(db, retraction_first):
    old, gone = await _two_revisions(db, "DELETE FROM events WHERE id = $1")
    assert gone.mutation.change is Change.RETRACTED
    late, tombstone = finish_item(old, [_fact(old, "old")]), finish_item(gone)
    await (_together(db, tombstone, late) if retraction_first else _together(db, late, tombstone))
    assert await _facts(db) == []
    assert await db.fetchval("SELECT processed_seq FROM knowledge_events") == gone.mutation.seq == 2


async def test_facts_written_before_a_concurrent_retraction_are_retracted(db):
    """Очередь об удалении ещё не знает: факты записаны, а отзыв, который ждал ту же строку, их снимает."""
    row = await _decision(db, "a")
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"facts": 1}
    await db.execute("DELETE FROM events WHERE id = $1", row)
    await run_pass(10)
    first, second = await asyncio.gather(run_facts(10, _forbidden), run_facts(10, _forbidden))
    assert first + second == {"retracted": 1}
    assert [row[3:] for row in await _facts(db) if row[4]] == [("retracted", True)]


async def test_a_decision_goes_from_the_event_to_a_fact(db):
    row = await _decision(db, "a")
    author = await db.fetchval("INSERT INTO entities (kind, canonical_name, aliases, metadata, created_at, updated_at)"
                               " VALUES ('person', 'Автор', '[]', '{}', now(), now()) RETURNING id")
    await db.execute("INSERT INTO event_entities (event_id, entity_id, role, token, source_of_link, confidence,"
                     " scope_ok, created_at) VALUES ($1, $2, 'author', 'x', 'test', 1, true, now())", row, author)
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert await _facts(db) == [("project:veranda", "решение", "Новый поставщик", "proposed", True)]
    assert await db.fetchval("SELECT author FROM knowledge_facts") == f"entity:{author}"
    assert not await run_facts(10, _forbidden), "повторный проход ничего не делает"


async def test_the_archive_is_never_taken(db):
    old = await _decision(db, "old")
    await _decision(db, "new")
    await db.execute("UPDATE events SET received_at = now() - interval '9 days' WHERE id = $1", old)
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert {row[0]: row[3] for row in await queue_rows(db)} == {"old": "pending", "new": "done"}


async def test_off_leaves_the_queue_as_it_was(db, monkeypatch):
    await _decision(db, "a")
    await run_pass(10)
    monkeypatch.setenv("KNOWLEDGE_FACTS", "off")
    before = await queue_rows(db)
    assert not await run_facts(10, _forbidden)
    assert await queue_rows(db) == before and await _facts(db) == []


async def test_money_waits_for_the_model(db, monkeypatch):
    await _decision(db, "m", "Оплатили счёт на 500 USD за кофе")
    await run_pass(10)
    assert await db.fetchval("SELECT reason FROM knowledge_queue") == "money"
    assert not await run_facts(10, _forbidden)
    assert [row[3] for row in await queue_rows(db)] == ["pending"]
    monkeypatch.setenv("KNOWLEDGE_FACTS", "model")
    monkeypatch.setattr(facts_worker, "queue_usable", lambda _: True)

    async def ask(prompt: str, event_id: int, key: str) -> str:
        return json.dumps({"facts": [{"kind": "transaction", "attribute": "сумма", "value": "500 за кофе", "unit": "USD",
                                      "quote": "счёт на 500 USD"}]}, ensure_ascii=False)

    assert await run_facts(10, ask) == {"facts": 1}
    assert (await _facts(db))[0][1:3] == ("сумма", "500 за кофе")


async def test_a_postponed_row_keeps_its_attempts(db):
    await _decision(db, "a")
    await run_pass(10)
    item = (await claim_items(10))[0]
    assert await postpone_item(item, "no_model", timedelta(hours=1))
    assert not await postpone_item(item, "no_model", timedelta(hours=1)), "строка уже не его"
    assert await claim_items(10) == []
    assert tuple(await db.fetchrow("SELECT status, attempts, outcome FROM knowledge_queue")) == (
        "pending", 0, "no_model")
