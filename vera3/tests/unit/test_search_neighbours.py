"""Соседние сообщения в выдаче MCP search: тот же чат, без повторов и скрытого."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from vera_mcp import read_tools as r
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_links import EventEntityRow
from vera_shared.events.neighbours import neighbours
from vera_shared.links.filters import EventFilter

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 12, 1, 12, 0, 0)


def event(eid: int, minutes: int, *, source: str = "telegram", status: str = "done",
          text: str | None = None, account: str = "a", nature: str | None = None,
          **meta: Any) -> EventRow:
    if source == "telegram" and "chat_id" in meta and "chat_type" not in meta:
        meta["chat_type"] = "user"
    return EventRow(id=eid, source=source, source_event_id=str(eid), account=account,
                    nature=nature,
                    content_text=f"Date: x\n---\n{text or f'msg {eid}'}",
                    occurred_at=T0 + timedelta(minutes=minutes),
                    triage_status=status, metadata_=meta)


async def add(*rows: EventRow) -> None:
    async with get_session() as s:
        s.add_all(rows)


def ids(found: dict[int, list[dict[str, Any]]], hit: int) -> list[int]:
    return [e["event_id"] for e in found.get(hit, [])]


async def test_ambiguous_chat_does_not_pull_in_private_messages(sqlite_db):
    await add(event(1, 0, chat_id=7, chat_type=None, chat_kind="group"),
              event(2, 1, chat_id=7, chat_type="user"),
              event(3, 2, chat_id=7, chat_type="user", account="other"))
    assert await neighbours([1], 2) == {}
    assert not ids(await neighbours([2], 2), 2)


async def test_same_chat_both_sides_in_time_order(sqlite_db):
    await add(event(1, -3, chat_id=7), event(2, -2, chat_id=7), event(3, -1, chat_id=7),
              event(4, 0, chat_id=7), event(5, 1, chat_id=7, author_label="Я"),
              event(6, 2, chat_id=8), event(7, 3, chat_id=7, status="hidden"),
              event(8, 25 * 60, chat_id=7))
    found = await neighbours([4], 2)
    assert ids(found, 4) == [2, 3, 5]
    assert found[4][2] == {"event_id": 5, "occurred_at": "2026-12-01T12:01:00",
                           "author": "Я", "text": "msg 5"}


async def test_hits_and_shown_neighbours_are_not_repeated(sqlite_db):
    await add(*[event(i, i, chat_id=7) for i in range(1, 6)])
    found = await neighbours([2, 3], 2)
    assert ids(found, 2) == [1, 4]
    assert ids(found, 3) == [5]


async def test_same_second_messages_split_by_id(sqlite_db):
    await add(event(1, 0, chat_id=7), event(2, 0, chat_id=7), event(3, 0, chat_id=7))
    assert ids(await neighbours([2], 1), 2) == [1, 3]


async def test_slack_thread_and_channel_feed(sqlite_db):
    sl = {"source": "slack", "channel_id": "C1"}
    await add(event(1, 0, ts="100", thread_ts="100", **sl),
              event(2, 1, ts="101", thread_ts=None, **sl),
              event(3, 2, ts="102", thread_ts="100", **sl),
              event(4, 3, ts="103", thread_ts="100", **sl),
              event(5, 4, ts="104", thread_ts=None, source="slack", channel_id="C2"))
    assert ids(await neighbours([3], 3), 3) == [1, 4]
    assert ids(await neighbours([1], 3), 1) == [2, 3, 4]
    assert ids(await neighbours([2], 3), 2) == [1]


async def test_sources_without_chats_and_long_text(sqlite_db):
    await add(event(1, 0, source="gmail"), event(2, 1, chat_id=7),
              event(3, 2, chat_id=7, text="слово " * 100))
    assert await neighbours([1], 2) == {}
    assert await neighbours([2], 0) == {}
    body = (await neighbours([2], 2))[2][0]["text"]
    assert len(body) <= 240 and body.endswith("…")


async def test_mcp_search_attaches_context(sqlite_db):
    await add(event(1, 0, chat_id=7, text="когда оплата?"),
              event(2, 1, chat_id=7, text="в пятницу"))
    data = {"results": [{"event_id": 1, "content_preview": "когда оплата?"}]}
    with patch.object(r, "search_brain", AsyncMock(return_value=data)):
        out = await r.search("оплата")
    assert [e["text"] for e in out["results"][0]["context"]] == ["в пятницу"]
    data = {"results": [{"event_id": 1}]}
    with patch.object(r, "search_brain", AsyncMock(return_value=data)):
        out = await r.search("оплата", context=0)
    assert "context" not in out["results"][0]


async def test_neighbours_stay_in_the_hit_account_and_workspace(sqlite_db):
    sl = {"source": "slack", "channel_id": "C1"}
    await add(event(1, -1, chat_id=7, account="other"), event(2, 0, chat_id=7),
              event(3, 1, chat_id=7, account="other"), event(4, 2, chat_id=7),
              event(5, -1, ts="1", account="ws2", **sl), event(6, 0, ts="2", account="ws1", **sl),
              event(7, 1, ts="3", account="ws2", **sl), event(8, 2, ts="4", account="ws1", **sl))
    assert ids(await neighbours([2], 3), 2) == [4]
    assert ids(await neighbours([6], 3), 6) == [8]


async def test_conversations_with_vera_are_not_neighbours(sqlite_db):
    await add(event(1, 0, chat_id=7), event(2, 1, chat_id=7, nature="conversation_with_me"),
              event(3, 2, chat_id=7, nature="world_event"))
    assert ids(await neighbours([1], 2), 1) == [3]


async def test_date_range_is_strict(sqlite_db):
    await add(*[event(i, i * 10, chat_id=7) for i in range(1, 6)])
    flt = EventFilter(start=T0 + timedelta(minutes=15), end=T0 + timedelta(minutes=45))
    assert ids(await neighbours([3], 5, flt), 3) == [2, 4]


async def test_people_filter_is_kept(sqlite_db):
    await add(*[event(i, i, chat_id=7) for i in range(1, 6)])
    async with get_session() as s:
        s.add_all([EventEntityRow(event_id=i, entity_id=11, role="author", token="x",
                                  source_of_link="alias", confidence=1.0, scope_ok=True)
                   for i in (1, 3, 5)])
    assert ids(await neighbours([3], 5, EventFilter(author_ids=(11,))), 3) == [1, 5]


async def test_mcp_search_passes_its_date_range_to_neighbours(sqlite_db):
    await add(event(1, -60, chat_id=7), event(2, 0, chat_id=7), event(3, 1, chat_id=7))
    data = {"results": [{"event_id": 2}]}
    with patch.object(r, "search_brain", AsyncMock(return_value=data)):
        out = await r.search("x", start="2026-12-01T11:30:00")
    assert [e["event_id"] for e in out["results"][0]["context"]] == [3]
