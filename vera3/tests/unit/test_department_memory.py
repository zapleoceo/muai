"""Agent access to Vera memory: a stubbed search service, real event rows."""
from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from dashboard.console.department import factories, listener, mcp, memory
from fastapi import HTTPException
from vera_shared.db.models import EventRow
from vera_shared.search_client import SearchUnavailable

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 15, 3, 5)


async def read(name: str, **kwargs: object) -> dict:
    return await mcp.call(name, kwargs, "read", document_ids=[], allowed=[name])


async def test_search_returns_rows_without_a_model_answer(monkeypatch):
    row = {"event_id": 7, "source": "telegram", "occurred_at": NOW.isoformat(),
           "content_preview": "token=abcdef123456 договор", "score": 0.4, "metadata": {"x": "private"}}
    stub = AsyncMock(return_value={"results": [row, {**row, "event_id": 8}], "answer": ""})
    monkeypatch.setattr(memory, "search_brain", stub)
    found = await read("vera.search", query="договор", limit=1, start="2026-12-01")
    assert [item["event_id"] for item in found["items"]] == [7]
    assert "договор" in found["items"][0]["content_preview"]
    assert "abcdef123456" not in json.dumps(found) and "private" not in json.dumps(found)
    assert stub.await_args.args[2:] == ("договор", 1)
    assert stub.await_args.kwargs == {"retrieve_only": True, "filters": {"start": "2026-12-01"}}
    for args in ({"query": "x"}, {"query": "договор", "start": "вчера"}, {"query": "договор", "limit": 31}):
        with pytest.raises(HTTPException) as error:
            factories.validate("vera.search", args)
        assert error.value.status_code == 422
    stub.side_effect = SearchUnavailable(500, "http://private.invalid")
    with pytest.raises(HTTPException) as down:
        await read("vera.search", query="договор")
    assert down.value.status_code == 502 and "private" not in str(down.value.detail)


async def test_event_text_is_paged_and_masked(sqlite_db):
    secret = "password=veryprivate"
    body = "А" * (memory.PAGE_CHARS - 10) + " " + secret + " " + "Б" * 100
    async with sqlite_db() as db:
        db.add_all([
            EventRow(id=1, source="voice", source_event_id="1", occurred_at=NOW, received_at=NOW,
                     content_text=body, transcript_text="расшифровка"),
            EventRow(id=2, source="voice", source_event_id="2", occurred_at=NOW, received_at=NOW,
                     content_text="скрыто", triage_status="hidden")])
    first = await read("vera.event", event_id=1)
    assert first["next_offset"] == memory.PAGE_CHARS == len(first["text"])
    last = await read("vera.event", event_id=1, offset=first["next_offset"])
    assert last["next_offset"] is None and last["text"].endswith("расшифровка")
    assert "veryprivate" not in first["text"] + last["text"]
    for missing in (2, 99):
        with pytest.raises(HTTPException) as error:
            await read("vera.event", event_id=missing)
        assert error.value.status_code == 404


async def test_incoming_event_carries_id_for_full_text(sqlite_db, monkeypatch):
    await listener.prepare("vera", "telegram")
    async with sqlite_db() as db:
        row = EventRow(source="telegram", source_event_id="m", occurred_at=NOW, received_at=NOW,
                       content_text="Длинный текст " * 100)
        db.add(row)
        await db.flush()
        event_id = row.id
    seen = []

    async def accept(*args):
        seen.append(args)
    await listener.poll({("vera", "telegram")}, accept)
    payload = seen[0][3]
    assert not payload["content_truncated"] and payload["event_id"] == event_id
    assert (await read("vera.event", event_id=event_id))["text"] == "Длинный текст " * 100
