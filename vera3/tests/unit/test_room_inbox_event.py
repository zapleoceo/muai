"""One inbox event through the Office: only Duet and DOT read it, hidden messages never appear."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from room_rpc_kit import enrolled_instance
from test_open_pool import _join
from vera_mcp.room_event_tools import room_inbox_event
from vera_mcp.server import build_app
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
DUET = "room-duet-0123456789-0123456789-0"
OTHER = "room-codex-abcdefghij-abcdefghij"


def ctx(actor):
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope={"mcp_client": actor})))


async def seed() -> None:
    now = utc_naive_now()

    def message(ident, minutes, text, *, chat=7, account="acc", status="done", days=0, **meta):
        return EventRow(id=ident, source="telegram", source_event_id=str(ident), account=account, content_text=text,
                        occurred_at=now - timedelta(minutes=minutes, days=days), triage_status=status,
                        metadata_={"chat_id": chat, "chat_type": "user", **meta})

    async with get_session() as s:
        s.add_all([
            message(1, 50, "too old", days=100),
            message(2, 40, "earlier", sender_username="bob"),
            message(3, 30, "answer", author_role="self"),
            message(4, 25, "secret", status="hidden"),
            message(5, 20, "other chat", chat=8),
            message(6, 15, "other account", account="acc2"),
            message(7, 10, "the question", sender_username="bob"),
            message(8, 5, "later"),
            EventRow(id=9, source="gmail", source_event_id="9", account="acc", content_text="x" * 300,
                     occurred_at=now, triage_status="done", metadata_={"from": "Ann <ann@example.com>"}),
            EventRow(id=10, source="gmail", source_event_id="10", account="acc", content_text="re: plan",
                     occurred_at=now, triage_status="done", metadata_={"thread_id": "t1"}),
            EventRow(id=11, source="gmail", source_event_id="11", account="acc", content_text="plan",
                     occurred_at=now, triage_status="done", metadata_={"thread_id": "t2"}),
        ])
        await s.commit()


async def test_duet_reads_the_event_with_the_dialog_before_it(sqlite_db):
    await seed()
    event = await room_inbox_event(7, ctx("claude-duet"))
    assert (event["text"], event["source"], event["sender"], event["owner"]) == (
        "the question", "telegram", "bob", False)
    assert event["occurred_at"] and event["truncated"] is False
    assert [(e["id"], e["text"], e["owner"]) for e in event["history"]] == [(2, "earlier", False), (3, "answer", True)]
    assert [e["id"] for e in (await room_inbox_event(7, ctx("claude-duet"), history=1))["history"]] == [3]
    assert (await room_inbox_event(7, ctx("claude-duet"), history=0))["history"] == []


async def test_long_text_is_cut_and_a_source_without_a_dialog_has_no_history(sqlite_db):
    await seed()
    event = await room_inbox_event(9, ctx("claude-duet"), max_chars=100)
    assert len(event["text"]) == 100 and event["truncated"] and event["history"] == []
    assert event["sender"].startswith("Ann")
    assert (await room_inbox_event(10, ctx("claude-duet")))["history"] == []


@pytest.mark.parametrize("ident", [4, 999])
async def test_hidden_and_missing_events_look_the_same(sqlite_db, ident):
    await seed()
    with pytest.raises(ToolError, match=f"event_not_found: {ident}"):
        await room_inbox_event(ident, ctx("claude-duet"))


async def test_dot_is_known_by_its_verified_session(sqlite_db):
    await seed()
    dot, dev = await _join(sqlite_db, "dot", "DOT"), await _join(sqlite_db, "dot", "Dev")
    assert (await room_inbox_event(7, ctx("dot"), instance=dot["instance"]))["id"] == 7
    for actor, handle in (("dot", dev["instance"]), ("dot", None), ("claude", None)):
        with pytest.raises(ToolError, match="not_allowed"):
            await room_inbox_event(7, ctx(actor), instance=handle)


async def test_the_tool_answers_over_mcp_and_tells_others_why_not(monkeypatch, sqlite_db):
    monkeypatch.setenv("MCP_TOKENS", "claude:owner-token-0123456789-0123456789")
    monkeypatch.setenv("ROOM_TOKENS", f"claude-duet:{DUET},codex:{OTHER}")
    await seed()
    app = build_app()

    async def read(client, token):
        handle = await enrolled_instance(client, token)
        response = await client.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "room_inbox_event", "arguments": {"event_id": 7, "instance": handle}}})
        return response.json()["result"]

    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client):
        mine = await read(client, DUET)
        assert not mine.get("isError"), mine
        assert mine["structuredContent"]["text"] == "the question"
        refused = await read(client, OTHER)
        assert refused["isError"] and "not_allowed" in refused["content"][0]["text"]
        assert "the question" not in str(refused)
