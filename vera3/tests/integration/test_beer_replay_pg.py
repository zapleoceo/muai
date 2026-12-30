"""Только синтетическая супергруппа. Проверяем реальные блокировки, триггеры и запись на PostgreSQL."""
from __future__ import annotations

import json
import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import add_event, drain, knowledge_base
from vera_shared.knowledge import accounts, extraction
from vera_shared.knowledge.beer_replay import ACCOUNT, PROJECT, Refused, replay
from vera_shared.projects.rules import chat_key
from vera_shared.telegram_accounts import TelegramSlot

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"), reason="Requires test PostgreSQL"),
    pytest.mark.asyncio,
]
CHAT = -1000000012345


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async def slots(_session):
        return [TelegramSlot("primary", "test", "connected", True, "test", 1, "fixture")]

    monkeypatch.setattr(accounts, "telegram_slots", slots)
    # Old installations refuse writes until the registry includes BEER AI.
    if extraction.EventContext(PROJECT).topic is None:
        monkeypatch.setattr(extraction, "VALID_PROJECTS", extraction.VALID_PROJECTS | {PROJECT})
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        await conn.execute("INSERT INTO link_cursor (name, event_id) VALUES ('forward', 100000)")
        await conn.execute("INSERT INTO project_membership (project, kind, key, source) "
                           "VALUES ('beer-ai','chat',$1,'owner:beer-ai')", str(chat_key(CHAT)))
        await conn.execute("INSERT INTO entities (id, type, name, attributes) VALUES (42,'person','Test','{}')")
        yield conn


async def event(db, number: int, *, chat: int = CHAT, project: str = "other", author: bool = True,
                account: str = ACCOUNT, **meta) -> int:
    row = await add_event(db, f"tg:{chat}:{number}", source="telegram", account=account, project=project,
                          metadata={"chat_id": chat, "msg_id": number, "chat_kind": "group",
                                    "is_supergroup": True, **meta})
    signal = json.dumps({"signals": [{"type": "decision", "summary": "Выбрали синий фонтан"}]})
    await db.execute("UPDATE events SET triage_metadata = $2::jsonb WHERE id = $1", row, signal)
    if author:
        await db.execute("INSERT INTO event_entities (event_id,entity_id,role,token,source_of_link,"
                         "confidence,scope_ok,created_at) VALUES ($1,42,'author','x','test',1,true,now())", row)
    return row


async def state(db) -> list:
    tables = ("knowledge_events", "knowledge_queue", "knowledge_changes", "knowledge_cursors",
              "knowledge_fact_runs", "link_cursor", "event_entities", "inbox_items")
    return [await db.fetch(f"SELECT * FROM {table} ORDER BY 1,2") for table in tables]


async def test_dry_run_replay_and_retry_keep_queue_author_and_history(db):
    await event(db, 1, project="personal")
    await event(db, 2, chat=CHAT - 1)
    await event(db, 3, account="tg:second")
    await event(db, 4, chat_kind="private")
    await event(db, 5, project="family")
    await event(db, 6, author=False)
    await event(db, 7, reply_to_msg_id=1)
    marked = await event(db, 8)
    await db.execute("INSERT INTO inbox_items(source_kind,source_ref,status,steps,personal)"
                     " VALUES ('event',$1,'new','[]',true)", str(marked))
    through = await event(db, 9, project="news")
    await event(db, 10)
    await drain()
    await db.execute("UPDATE knowledge_events SET facts_seq=seq, facts_rule='rules-3'")
    before = await state(db)
    check = await replay(CHAT, through, 5)
    assert check == {"selected": 5, "projects": 2, "candidates": 2, "protected": 3}
    assert not await db.fetchval("SELECT count(*) FROM events WHERE project='beer-ai'")
    assert not await db.fetchval("SELECT count(*) FROM knowledge_facts")
    assert await replay(CHAT, through, 5, apply=True) == check
    again = await replay(CHAT, through, 5, apply=True)
    assert again["projects"] == again["candidates"] == 0
    assert await state(db) == before
    ids = await db.fetch("SELECT metadata->>'msg_id' FROM events WHERE project='beer-ai' ORDER BY id")
    assert [row[0] for row in ids] == ["1", "9"]
    facts = await db.fetch("SELECT entity_id, author, status, version FROM knowledge_facts")
    assert list(map(tuple, facts)) == [("project:beer-ai", "entity:42", "proposed", 1)] * 2


async def test_refuse_wrong_binding_closed_source_stale_revision_and_worker(db, monkeypatch):
    await event(db, 1)
    through = await event(db, 2)
    await drain()
    with pytest.raises(Refused, match="count_changed"):
        await replay(CHAT, through, 1, apply=True)
    await db.execute("UPDATE knowledge_queue SET status='processing'")
    with pytest.raises(Refused, match="worker_busy"):
        await replay(CHAT, through, 2, apply=True)
    await db.execute("UPDATE knowledge_queue SET status='pending'")
    await db.execute("UPDATE events SET content_text='edited' WHERE id=$1", through)
    with pytest.raises(Refused, match="stale_revision"):
        await replay(CHAT, through, 2, apply=True)
    assert not await db.fetchval("SELECT count(*) FROM knowledge_facts")
    await db.execute("UPDATE project_membership SET source='auto'")
    with pytest.raises(Refused, match="unverified_binding"):
        await replay(CHAT, through, 2, apply=True)
    await db.execute("UPDATE project_membership SET source='owner:beer-ai'")

    async def offline(_session):
        return []

    monkeypatch.setattr(accounts, "telegram_slots", offline)
    with pytest.raises(Refused, match="closed_source"):
        await replay(CHAT, through, 2, apply=True)
    assert not await db.fetchval("SELECT count(*) FROM events WHERE project='beer-ai'")


async def test_exact_window_of_107_with_only_two_decisions(db):
    for i in range(1, 108):
        through = await event(db, i, project=("other", "news", "personal")[i % 3])
        if i > 2:
            await db.execute("UPDATE events SET triage_metadata='{}' WHERE id=$1", through)
    await drain()
    await db.execute("UPDATE knowledge_events SET facts_seq=seq WHERE event_row_id <= 96")
    await db.execute("UPDATE knowledge_queue SET status='skipped' WHERE event_key IN "
                     "(SELECT event_key FROM knowledge_events WHERE event_row_id=$1)", through)
    before = await state(db)
    result = await replay(CHAT, through, 107, apply=True)
    assert result == {"selected": 107, "projects": 107, "candidates": 2}
    assert await state(db) == before
    assert await db.fetchval("SELECT count(*) FROM knowledge_facts") == 2
    assert await db.fetchval("SELECT count(*) FROM events WHERE project='beer-ai'") == 107


@pytest.mark.parametrize("apply", [False, True])
async def test_mixed_chat_keys_keep_exact_event_metadata_pair_and_scope(db, apply):
    short = chat_key(CHAT)
    full_row = await event(db, 1)
    short_row = await event(db, 2, chat=short)
    await event(db, 3, chat=short + 1)
    await event(db, 4, chat=short, chat_kind="private")
    await event(db, 5, chat=short, project="family")
    await event(db, 6, chat=short, is_supergroup=False)
    await event(db, 7, chat=short, account="tg:second")
    marked = await event(db, 8, chat=short)
    await db.execute("INSERT INTO inbox_items(source_kind,source_ref,status,steps,personal)"
                     " VALUES ('event',$1,'new','[]',true)", str(marked))
    mismatch = await event(db, 9)
    await db.execute("UPDATE events SET source_event_id=$2 WHERE id=$1",
                     mismatch, f"tg:{short}:9")
    through = await event(db, 10, chat=short)
    await db.execute("UPDATE events SET source_event_id=$2 WHERE id=$1",
                     through, f"tg:{CHAT}:10")
    await drain()
    before = await state(db)
    with pytest.raises(Refused, match="invalid_scope"):
        await replay(short, through, 3, apply=apply)
    result = await replay(CHAT, through, 3, apply=apply)
    assert result == {"selected": 3, "projects": 2, "candidates": 2, "protected": 1}
    assert await state(db) == before
    changed = await db.fetch("SELECT id FROM events WHERE project='beer-ai' ORDER BY id")
    assert [row[0] for row in changed] == ([full_row, short_row] if apply else [])
    assert await db.fetchval("SELECT count(*) FROM knowledge_facts") == (2 if apply else 0)
    await db.execute("UPDATE project_membership SET source='auto'")
    with pytest.raises(Refused, match="unverified_binding"):
        await replay(CHAT, through, 3, apply=apply)
