"""Личный Zalo: чтение под разрешением, на синтетических событиях, без сети."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from vera_mcp import zalo_send
from vera_mcp.server import build_room_mcp
from vera_mcp.zalo_read_tool import room_zalo
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.room import privacy

pytestmark = pytest.mark.asyncio
ACCOUNT = "zalo:" + "a" * 24
OTHER = "zalo:" + "b" * 24


def ctx(agent: str = "dot") -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope={"mcp_client": agent})))


async def seed() -> None:
    async with get_session() as db:
        for ident, account, kind, status, source, title in (
            (1, ACCOUNT, "private", "done", "zalo", "Lan"),
            (2, ACCOUNT, "private", "done", "zalo", "Lan"),
            (3, ACCOUNT, "group", "done", "zalo", "Family"),
            (4, OTHER, "private", "done", "zalo", "Other"),
            (5, ACCOUNT, "private", "hidden", "zalo", "Hidden"),
            (6, ACCOUNT, "private", "done", "telegram", "Foreign"),
        ):
            db.add(EventRow(
                id=ident, source=source, source_event_id=f"fixture:{ident}", account=account,
                category=kind, occurred_at=datetime(2026, 12, 30), triage_status=status,
                content_text="Author: Lan [counterparty]\n---\n" + "x" * (3000 if ident == 2 else 1),
                metadata_={"chat_id": "202", "chat_title": title, "message_id": str(ident),
                           "history": ident == 1, "from_me": ident == 2},
            ))


@pytest_asyncio.fixture
async def permitted(sqlite_db, monkeypatch):
    async def profile(agent, handle):
        return {"session": {"d": "DOT", "u": "Duet", "c": "dev"}.get(handle)}
    monkeypatch.setattr(privacy, "instance_profile", profile)
    await seed()


@pytest.mark.parametrize("agent,instance", [("dot", "c"), ("dot", None), ("pm", "c"), ("codex", "c")])
async def test_denied_before_audit_or_receiver(permitted, monkeypatch, agent, instance):
    async def forbidden():
        pytest.fail("unauthorized socket access")
    monkeypatch.setattr(zalo_send, "receiver_status", forbidden)
    for action in ("status", "chats", "history"):
        with pytest.raises(ToolError, match="not_allowed"):
            await room_zalo(action, ctx(agent), instance=instance)
    async with get_session() as db:
        assert list(await db.scalars(select(McpAuditRow))) == []


@pytest.mark.parametrize("agent,instance", [("dot", "d"), ("claude-duet", "u")])
async def test_scoped_pagination_search_and_history(permitted, agent, instance):
    async def read(action, **kw):
        return await room_zalo(action, ctx(agent), instance=instance, **kw)
    first = await read("chats", limit=1)
    assert first["truncated"] and first["next_offset"] == 1
    all_chats = (await read("chats"))["chats"]
    assert len(all_chats) == 3
    assert {row["title"] for row in all_chats} == {"Lan", "Family", "Other"}
    assert (await read("chats", query="%"))["chats"] == []
    assert len((await read("chats", query="Fam"))["chats"]) == 1
    assert len((await read("chats", account=OTHER))["chats"]) == 1
    assert len((await read("chats", offset=1))["chats"]) == 2
    args = {"account": ACCOUNT, "kind": "private", "chat_id": "202"}
    page = await read("history", limit=1, **args)
    assert page["next_before_id"] == 2 and page["truncated"]
    assert page["messages"][0]["from_me"] and page["messages"][0]["truncated"]
    assert len(page["messages"][0]["text"]) <= 2000
    older = await read("history", before_id=2, **args)
    assert [row["event_id"] for row in older["messages"]] == [1]
    assert older["messages"][0]["history"] and older["next_before_id"] is None
    for cursor in (3, 4, 5, 6, 999):
        with pytest.raises(LookupError, match="cursor_not_found_in_chat"):
            await read("history", before_id=cursor, **args)
    with pytest.raises(ToolError):
        await read("history")
    assert (await read("history", **{**args, "chat_id": "999"}))["messages"] == []
    async with get_session() as db:
        audits = list(await db.scalars(select(McpAuditRow)))
    assert audits and all(set(row.args) == {"action"} and row.target_id is None for row in audits)


async def test_status_is_safe_and_does_not_pair(permitted, monkeypatch):
    seen = []
    def receiver(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={
            "state": "connected", "linked": True, "delivered": 0, "cookie": "fixture-secret", "image": "fixture-qr",
        })
    monkeypatch.setenv("ZALO_SEND_SOCKET", "/fixture/send.sock")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(receiver))
    answer = await room_zalo("status", ctx(), instance="d")
    assert answer == {"ok": True, "state": "connected", "linked": True, "delivered": 0}
    assert seen == ["/status"]
    monkeypatch.delenv("ZALO_SEND_SOCKET")
    assert await zalo_send.receiver_status() == {"ok": False, "state": "unavailable"}


@pytest.mark.parametrize("answer", [{}, {"state": "connected", "linked": "yes"}, None])
async def test_status_unavailable_on_old_or_broken_receiver(monkeypatch, answer):
    monkeypatch.setenv("ZALO_SEND_SOCKET", "/fixture/send.sock")
    def receiver(request):
        if answer is None:
            raise httpx.ConnectError("fixture", request=request)
        return httpx.Response(200, json=answer)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(receiver))
    assert await zalo_send.receiver_status() == {"ok": False, "state": "unavailable"}


async def test_registered_tool_schema():
    tool = next(tool for tool in await build_room_mcp().list_tools() if tool.name == "room_zalo")
    schema = tool.input_schema["properties"]
    assert schema["limit"]["maximum"] == 50
    assert "send" not in str(schema["action"])
