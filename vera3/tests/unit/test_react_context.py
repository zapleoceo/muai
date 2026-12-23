"""Draft context reads one chat, whichever id spelling the event was stored under."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.react_context import chat_lines, source_message_id
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
RAW = 1234567890
SUPERGROUP = -1001234567890


async def test_raw_and_marked_rows_of_one_chat_join_and_a_same_number_user_stays_out(sqlite_db):
    now = utc_naive_now()
    stored = [(SUPERGROUP, None), (RAW, "user"), (RAW, "channel")]
    async with get_session() as db:
        rows = [EventRow(source="telegram", source_event_id=f"tg:{chat}:{n}:{kind}",
                         content_text=f"head\n---\nline {n}", occurred_at=now - timedelta(minutes=5 - n),
                         metadata_={"chat_id": chat, "chat_type": kind, "direction": "received"})
                for n, (chat, kind) in enumerate(stored)]
        db.add_all(rows)
        await db.flush()
        last = rows[-1].id
    assert [line.text for line in await chat_lines(SUPERGROUP, last)] == ["line 0", "line 2"]
    assert [line.text for line in await chat_lines(RAW, last)] == ["line 1"]


async def _stored(text, raw, chat_type, kind="group", msg_id=7):
    meta = {"chat_id": raw, "chat_kind": kind, "direction": "received", "msg_id": msg_id}
    if chat_type:
        meta["chat_type"] = chat_type
    async with get_session() as db:
        row = EventRow(source="telegram", source_event_id=f"tg:{raw}:{msg_id}:{chat_type}",
                       metadata_=meta, content_text=text, occurred_at=utc_naive_now())
        db.add(row)
        await db.flush()
        return row


async def test_basic_group_and_private_chat_with_one_number_stay_apart(sqlite_db):
    await _stored("private", 11, "user", "private", msg_id=8)
    group = await _stored("group", 11, "chat")
    dm = await _stored("dm", 11, "user", "private", msg_id=9)
    assert [line.text for line in await chat_lines(-11, group.id)] == ["group"]
    assert [line.text for line in await chat_lines(11, dm.id)] == ["private", "dm"]


async def test_dialogue_context_uses_primary_account_and_ignores_hidden_lines(sqlite_db):
    now = utc_naive_now()
    entries = [
        (None, "legacy question"),
        ("userbot:secondary", "secondary account"),
        ("userbot", "anchor"),
        ("userbot", "hidden line"),
        ("userbot", "follow-up"),
    ]
    async with get_session() as db:
        rows = [EventRow(
            source="telegram", source_event_id=f"context-{n}", account=account,
            content_text=body, occurred_at=now + timedelta(seconds=n),
            metadata_={"chat_id": 11, "chat_type": "user", "msg_id": n},
        ) for n, (account, body) in enumerate(entries)]
        rows[3].triage_status = HIDDEN_STATUS
        db.add_all(rows)
        await db.flush()
        secondary_id, anchor_id, follow_id = rows[1].id, rows[2].id, rows[4].id

    context = await chat_lines(11, anchor_id, after=timedelta(minutes=2))
    assert [line.text for line in context] == ["legacy question", "anchor", "follow-up"]
    assert [line.event_id for line in context[1:]] == [anchor_id, follow_id]
    assert all(line.at is not None for line in context)
    assert await chat_lines(11, secondary_id, after=timedelta(minutes=2)) == []
    assert await source_message_id(secondary_id) is None

    draft = await chat_lines(11, anchor_id)
    assert [line.text for line in draft] == ["legacy question", "anchor"]
    assert all(line.event_id is None and line.at is None for line in draft)
