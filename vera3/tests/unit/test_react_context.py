"""Draft context reads one chat, whichever id spelling the event was stored under."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.react_context import chat_lines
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
