"""Real IT STEP source, queue, storage and readback, with only the triage reply supplied locally."""
from __future__ import annotations

import json
import os
from typing import Any

import pytest
import pytest_asyncio
from brain_triage import triage_calls, work_memory
from knowledge_pg_kit import add_event, add_mailbox, knowledge_base
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.knowledge.extraction import UNMARKED_RULE
from vera_shared.knowledge.facts_worker import run_facts
from vera_shared.knowledge.intake import run_pass

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"), reason="Requires a test database"),
    pytest.mark.asyncio,
]
ACCOUNT = "work@fixture.invalid"
CONTACT = "Контакт приёмной office@fixture.invalid"


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
        monkeypatch.setenv("KNOWLEDGE_FACTS", "rules")
        monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2025-11-30")
        await conn.execute("INSERT INTO link_cursor(name,event_id) VALUES ('forward',1000000)")
        await add_mailbox(conn, ACCOUNT)
        await conn.execute("INSERT INTO project_membership(project,kind,key,source)"
                           " VALUES ('itstep','account',$1,'fixture')", ACCOUNT)
        yield conn


async def _message(db: Any, key: str, body: str, kind: str, label: str = "", *,
                   quote: str | None = None, project: str = "itstep", selected: bool = True) -> int:
    ident = await add_event(db, key, body, source="gmail", account=ACCOUNT, project=project)
    async with get_session() as session:
        item = await session.get(EventRow, ident)
        policy, ids = await work_memory.guidance([item])
    assert (ident in ids) == selected
    if selected:
        assert "[контакт]" in work_memory.instruction(policy, ids)
    summary = (f"[{label}] " if label else "") + (quote or body)
    result = {"project": project, "signals": [{"type": kind, "summary": summary, "date": None}]}
    triage_calls._scope(result, ids, ident)
    await db.execute("UPDATE events SET triage_metadata=$1::jsonb WHERE id=$2", json.dumps(result), ident)
    return ident


async def _forbidden(*args: Any) -> None:
    raise AssertionError("No second model call")


async def test_itstep_rules_write_five_proposals_once(db):
    cases = [
        ("decision", "", "Решили открыть набор 15 января"),
        ("event", "срок", "Срок подачи заявки 15 января"),
        ("news", "контакт", CONTACT),
        ("news", "факт", "В группе 17 человек"),
        ("decision", "", "Решили назначить контактным лицом Анну office@fixture.invalid"),
    ]
    for index, (kind, label, body) in enumerate(cases):
        await _message(db, str(index), body, kind, label)
    await run_pass(20)
    assert await run_facts(20, _forbidden) == {"facts": 5}
    await run_pass(20)
    assert not await run_facts(20, _forbidden)
    rows = await db.fetch("SELECT e.event_id, f.entity_id, f.attribute, f.value, f.status, f.current, f.rule"
                          " FROM knowledge_facts f JOIN knowledge_events e USING(event_key) ORDER BY e.event_id")
    assert [tuple(row) for row in rows] == [
        (str(i), "project:itstep", label or "решение", body, "proposed", True, UNMARKED_RULE)
        for i, (_, label, body) in enumerate(cases)
    ]


async def test_ineligible_or_changed_work_evidence_never_writes(db):
    await _message(db, "wrong", "В группе 17 человек", "news", "факт", quote="В группе 18 человек")
    await _message(db, "part", "Не согласован срок 15 января", "event", "срок", quote="срок 15 января")
    await _message(db, "question", "Срок 15 января?", "event", "срок")
    await _message(db, "other", CONTACT, "news", "контакт", project="veranda", selected=False)
    await _message(db, "ordinary", CONTACT, "news")
    await _message(db, "code", "Код входа 123456", "news", "факт")
    hidden = await _message(db, "hidden", CONTACT, "news", "контакт")
    moved = await _message(db, "moved", CONTACT, "news", "контакт")
    await run_pass(20)
    await db.execute("INSERT INTO inbox_items (source_kind, source_ref, status, steps, personal)"
                     " VALUES ('event', $1, 'new', '[]', true)", str(hidden))
    await db.execute("UPDATE events SET project='veranda' WHERE id=$1", moved)
    await run_facts(20, _forbidden)
    assert not await db.fetchval("SELECT count(*) FROM knowledge_facts")
    await _message(db, "revoked", CONTACT, "news", "контакт")
    await run_pass(20)
    await db.execute("UPDATE gmail_accounts SET is_active=false WHERE email=$1", ACCOUNT)
    await run_facts(20, _forbidden)
    assert not await db.fetchval("SELECT count(*) FROM knowledge_facts")
