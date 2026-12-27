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
from vera_shared.db.engine import get_session
from vera_shared.graph.merge import merge_entities
from vera_shared.graph.unmerge import unmerge
from vera_shared.knowledge import facts_worker
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.events_view import event_key
from vera_shared.knowledge.extraction import UNMARKED_RULE
from vera_shared.knowledge.facts import Fact, evidence_of
from vera_shared.knowledge.facts_lock import lock_fact_moves
from vera_shared.knowledge.facts_repo import load_history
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
SIGNALS = json.dumps({"signals": [{"type": "decision", "summary": "Выбран новый поставщик"}]}, ensure_ascii=False)


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        await run_sql(conn, FACTS_INDEX)
        monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
        monkeypatch.setenv("KNOWLEDGE_FACTS", "rules")
        monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", (datetime.now() - timedelta(days=2)).isoformat())
        await _linked(conn, 10**9)
        yield conn


async def _linked(db, event_id: int) -> None:
    """Связи событий с людьми построены до этого номера."""
    await db.execute("INSERT INTO link_cursor (name, event_id) VALUES ('forward', $1)"
                     " ON CONFLICT (name) DO UPDATE SET event_id = $1", event_id)


async def _forbidden(*_):
    raise AssertionError("model asked")


async def _decision(db, key: str, project: str | None = "veranda") -> int:
    row = await add_event(db, key, DECISION, project=project)
    await db.execute("UPDATE events SET triage_metadata = $2::jsonb WHERE id = $1", row, SIGNALS)
    return row


async def _entity(db) -> int:
    return await db.fetchval("INSERT INTO entities (type, name, attributes) VALUES ('person', 'Автор', '{}') RETURNING id")


async def _author(db, row: int, entity: int) -> None:
    await db.execute("INSERT INTO event_entities (event_id, entity_id, role, token, source_of_link, confidence,"
                     " scope_ok, created_at) VALUES ($1, $2, 'author', 'x', 'test', 1, true, now())", row, entity)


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


async def test_two_replicas_retract_written_facts_once(db):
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
    author = await _entity(db)
    await _author(db, row, author)
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert await _facts(db) == [("project:veranda", "решение", "Выбран новый поставщик", "proposed", True)]
    assert await db.fetchval("SELECT author FROM knowledge_facts") == f"entity:{author}"
    assert not await run_facts(10, _forbidden), "повторный проход ничего не делает"


async def test_the_archive_is_never_taken(db):
    old = await _decision(db, "old")
    await _decision(db, "new")
    await db.execute("UPDATE events SET received_at = now() - interval '9 days' WHERE id = $1", old)
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert {row[0]: row[3] for row in await queue_rows(db)} == {"old": "pending", "new": "done"}


@pytest.mark.parametrize(("mode", "facts"), [("rules", 1), ("model", 0)])
async def test_only_the_rules_cycle_takes_an_unmarked_record(db, monkeypatch, mode, facts):
    monkeypatch.setenv("KNOWLEDGE_FACTS", mode)
    monkeypatch.setattr(facts_worker, "queue_usable", lambda _: False)
    for key, mark in (("unmarked", None), ("personal", True)):
        await db.execute("INSERT INTO inbox_items (source_kind, source_ref, status, steps, personal)"
                         " VALUES ('event', $1, 'new', '[]', $2)", str(await _decision(db, key)), mark)
    await run_pass(10)
    await run_facts(10, _forbidden)
    assert len(await _facts(db)) == facts
    assert [r[0] for r in await db.fetch("SELECT rule FROM knowledge_facts")] == [UNMARKED_RULE] * facts


async def test_off_leaves_the_queue_as_it_was(db, monkeypatch):
    await _decision(db, "a")
    await run_pass(10)
    monkeypatch.setenv("KNOWLEDGE_FACTS", "off")
    before = await queue_rows(db)
    assert not await run_facts(10, _forbidden)
    assert await queue_rows(db) == before and await _facts(db) == []


async def test_the_model_does_not_see_a_reply_to_a_closed_message(db, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_FACTS", "model")
    monkeypatch.setattr(facts_worker, "queue_usable", lambda _: True)
    roots = {1: ("Пароль от стенда лежит у дежурного", "veranda"), 2: ("Обсудим поездку", "family"),
             3: ("Обсудим поставку", "veranda"), 4: ("Обсудим аренду", "veranda")}
    for number, (body, project) in roots.items():
        await add_event(db, f"tg:1:{number}", body, project=project, metadata={"msg_id": number},
                        status="hidden" if number == 4 else "done")
        await add_event(db, f"tg:1:{number + 10}", f"Оплатили {number}00 USD", project="veranda",
                        metadata={"msg_id": number + 10, "reply_to_msg_id": number})
    await run_pass(10)
    seen = []

    async def ask(prompt, *_):
        seen.append(prompt)
        return json.dumps({"facts": [{"kind": "transaction", "attribute": "сумма", "value": "300", "unit": "USD",
                                      "quote": "Оплатили 300 USD"}]}, ensure_ascii=False)

    while await run_facts(10, ask):
        pass
    assert seen == ["Оплатили 300 USD"]
    assert [tuple(r) for r in await db.fetch("SELECT event_key, question_key FROM knowledge_facts WHERE current")] == [
        (event_key("vera_chat", "dima", "tg:1:13"), event_key("vera_chat", "dima", "tg:1:3"))]


async def test_money_waits_for_the_model(db, monkeypatch):
    await add_event(db, "m", "Оплатили счёт на 500 USD за кофе", project="veranda")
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


async def test_an_event_waits_until_its_author_is_linked(db):
    row = await _decision(db, "a", project="other")
    await _linked(db, row - 1)
    await run_pass(10)
    assert not await run_facts(10, _forbidden)
    assert [status for *_, status in await queue_rows(db)] == ["pending"]
    author = await _entity(db)
    await _author(db, row, author)
    await _linked(db, row)
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert (await _facts(db))[0][0] == f"entity:{author}"


@pytest.mark.parametrize("edited", ["Нет", "12", "Оплатили 500 USD", "Решили иначе. " * 200])
async def test_an_edit_that_waits_still_ends_the_old_fact(db, edited):
    row = await _decision(db, "a")
    await run_pass(10)
    await run_facts(10, _forbidden)
    await db.execute("UPDATE events SET content_text = $2, triage_metadata = '{}' WHERE id = $1", row, edited)
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"stale": 1}
    assert [fact[3:] for fact in await _facts(db)] == [("proposed", False), ("superseded", True)]
    assert [status for *_, status in await queue_rows(db)] == ["done", "pending"], "новая ревизия всё ещё ждёт"
    assert not await run_facts(10, _forbidden)


async def test_the_row_of_a_deleted_event_is_closed(db):
    row = await _decision(db, "a")
    await run_pass(10)
    await db.execute("DELETE FROM events WHERE id = $1", row)
    await run_pass(10)
    assert await run_facts(10, _forbidden) == {"retracted": 1}
    assert [status for *_, status in await queue_rows(db)] == ["skipped", "done"]


async def test_a_merge_renames_facts_the_way_the_next_revision_will_look_for_them(db):
    keep, drop = await _entity(db), await _entity(db)
    await add_event(db, "a", DECISION)
    await run_pass(10)
    [item] = await claim_items(10)
    fact = Fact(entity_key(drop), "place", "v", "author", item.mutation.ref)
    derived = Fact("person:1", "summary", "v", "author", item.mutation.ref, derived_from=(evidence_of(fact),))
    assert await finish_item(item, [fact, derived])
    snapshot = "SELECT fact_id, entity_id, derived_from::text FROM knowledge_facts ORDER BY attribute"
    before = await db.fetch(snapshot)

    report = await merge_entities(keep, [drop], "x")

    moved = Fact(entity_key(keep), "place", "v", "author", item.mutation.ref)
    async with get_session() as s:
        assert [f.entity_id for f in await load_history(s, moved.fact_id)] == [entity_key(keep)]
        [summary] = await load_history(s, derived.fact_id)
    assert summary.derived_from == (evidence_of(moved),)
    await unmerge(report)
    assert await db.fetch(snapshot) == before


async def test_a_fact_parsed_during_a_merge_waits_and_goes_to_the_remaining_card(db):
    keep, drop = await _entity(db), await _entity(db)
    row = await _decision(db, "a", project=None)
    await _author(db, row, drop)
    await run_pass(10)
    [item] = await claim_items(10)
    fact = Fact(entity_key(drop), "place", "v", entity_key(drop), item.mutation.ref)
    async with get_session() as s:
        report = await merge_entities(keep, [drop], "x", session=s)
        writing = asyncio.create_task(finish_item(item, [fact]))
        await asyncio.sleep(0.5)
        assert not writing.done()
    assert await writing is False
    assert await _facts(db) == []

    await db.execute("UPDATE knowledge_queue SET retry_at = NULL")
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert {found[0] for found in await _facts(db)} == {entity_key(keep)}
    await unmerge(report)
    assert await db.fetchval("SELECT count(*) FROM entities WHERE id = $1", drop) == 1


async def test_a_fact_parsed_during_an_undo_goes_to_the_returned_card(db):
    keep, drop = await _entity(db), await _entity(db)
    await _author(db, await _decision(db, "a", project=None), drop)
    report = await merge_entities(keep, [drop], "x")
    await run_pass(10)
    [item] = await claim_items(10)
    fact = Fact(entity_key(keep), "place", "v", entity_key(keep), item.mutation.ref)
    await unmerge(report)
    assert await finish_item(item, [fact]) is False
    await db.execute("UPDATE knowledge_queue SET retry_at = NULL")
    assert await run_facts(10, _forbidden) == {"facts": 1}
    assert {found[0] for found in await _facts(db)} == {entity_key(drop)}


async def test_merge_and_undo_wait_for_the_lock_before_touching_the_graph(db):
    keep, drop, other = await _entity(db), await _entity(db), await _entity(db)
    report = await merge_entities(keep, [drop], "x")
    for change in (lambda: merge_entities(keep, [other], "x"), lambda: unmerge(report)):
        async with get_session() as s:
            await lock_fact_moves(s)
            task = asyncio.create_task(change())
            await asyncio.sleep(0.5)
            assert not task.done()
            # Строки графа свободны: ожидающий ещё ничего не занял.
            await db.execute("SELECT 1 FROM entities FOR UPDATE NOWAIT")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
