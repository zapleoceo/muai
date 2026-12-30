"""Test the private connector route and real client together, without network calls."""
from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from hub_support import HUB_KEY, SECRET, FakeUpstream, router, row
from vera_hub import agent_tools as runtime
from vera_hub.app import build_app
from vera_hub.upstreams import Registry, Upstream
from vera_shared.hub import agent_access, agent_tools
from vera_shared.hub.secrets import seal

pytestmark = pytest.mark.asyncio
SUBJECT = "tool:vera:search"
NAME = "sniffer__catalog__search_listings"
SEARCH_KEY = "s" * 48


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    monkeypatch.setenv("HUB_SEARCH_KEY", SEARCH_KEY)
    connector = row(1, "sniffer", "catalog", "https://catalog.example/mcp",
                    auth_kind="bearer", secret_enc=seal(SECRET))
    reads = ["search_listings", "send_get", "get_secret", "list_files_upload"]
    fake = FakeUpstream([*reads, "list_watches"], read_only=frozenset(reads))
    reg = Registry(AsyncMock(return_value=[connector]), router({"catalog.example": fake}))
    app = build_app(reg, background=False)
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(agent_tools, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: httpx.AsyncClient(transport=transport, **kw)))
    grants = ["sniffer/catalog"]
    monkeypatch.setattr(agent_access, "allowed_connectors", AsyncMock(return_value=grants))
    monkeypatch.setattr(runtime, "record_call", lambda *a, **kw: None)
    return SimpleNamespace(reg=reg, fake=fake, grants=grants, connector=connector, transport=transport)


async def test_signed_client_honours_revoke_and_disable(hub):
    for subject in (SUBJECT, "tool:sniffer:search", "role:vera:secretary", "persona:1"):
        tools = await agent_tools.list_tools(subject)
        assert [t["name"] for t in tools] == [NAME]
        assert tools[0]["annotations"] == {"readOnlyHint": True}
    answer = await agent_tools.call_tool(SUBJECT, NAME, {})
    assert answer["isError"] is False and "called search_listings" in str(answer)
    assert "X-Vera-Hub-Agent" not in hub.fake.requests[-1].headers
    for tool, args in ((NAME, {"other": True}), (NAME, {"url": "https://example.org"}),
                       (NAME, {"x": "y" * 16384}), ("sniffer__catalog__send_get", {}),
                       ("vera__memory__search", {})):
        assert (await agent_tools.call_tool(SUBJECT, tool, args))["isError"]
    hub.connector.enabled = False
    assert (await agent_tools.call_tool(SUBJECT, NAME, {}))["isError"]
    hub.connector.enabled = True
    hub.grants.clear()
    assert await agent_tools.list_tools(SUBJECT) == []
    assert (await agent_tools.call_tool(SUBJECT, NAME, {}))["isError"]
    assert hub.fake.calls() == ["search_listings"]


async def test_internal_mcp_gets_only_opaque_identity(hub, monkeypatch):
    monkeypatch.setenv("HUB_INTERNAL_HOSTS", "catalog.example")
    assert not (await agent_tools.call_tool(SUBJECT, NAME, {}))["isError"]
    assert hub.fake.requests[-1].headers["X-Vera-Hub-Agent"].startswith("ai_")


async def test_private_signature_scope_replay_and_age(hub):
    async with httpx.AsyncClient(transport=hub.transport, base_url="http://test") as http:
        async def send(subject=SUBJECT, nonce="0" * 32, age=0, key=SEARCH_KEY):
            raw = json.dumps({"subject": subject, "op": "list", "nonce": nonce, "at": int(time.time())-age}).encode()
            headers = {agent_tools.SIGNATURE: agent_tools.sign_agent_request(key, raw)}
            return (await http.post(agent_tools.PATH, headers=headers, content=raw)).status_code
        assert await send(subject="persona:1") == 403
        assert await send(subject="tool:vera:search-extra") == 403
        assert await send(key="unrelated") == 403
        assert await send(age=40) == 403
        assert await send() == 200
        assert await send() == 403
        assert await send(subject="persona:1", nonce=secrets.token_hex(16), key=HUB_KEY) == 200


async def test_recheck_after_semaphore_queue(hub, monkeypatch):
    hub.connector.max_concurrency = 1
    assert await agent_tools.list_tools(SUBJECT)
    gate = hub.reg._gate(Upstream.of(hub.connector))
    waiting = asyncio.Event()
    original = gate.acquire

    async def acquire():
        waiting.set()
        return await original()

    await original()
    monkeypatch.setattr(gate, "acquire", acquire)
    call = asyncio.create_task(agent_tools.call_tool(SUBJECT, NAME, {}))
    await asyncio.wait_for(waiting.wait(), 1)
    hub.grants.clear()
    gate.release()
    assert (await call)["isError"] and not hub.fake.calls()


async def test_revocation_during_catalog_and_response(hub, monkeypatch):
    check = AsyncMock(side_effect=[False, True, False])
    monkeypatch.setattr(agent_access, "connector_allowed", check)
    assert (await agent_tools.call_tool(SUBJECT, NAME, {}))["isError"]
    assert not hub.fake.calls()
    assert (await agent_tools.call_tool(SUBJECT, NAME, {}))["isError"]
    assert hub.fake.calls() == ["search_listings"]


async def test_schema_and_text_are_untrusted(hub):
    up = Upstream.of(hub.connector)
    spec = {"name": "search", "description": SECRET, "annotations": {"readOnlyHint": True}}
    for prop in ({"$ref": "https://example.org/schema"}, {"$dynamicRef": "#x"},
                 {"pattern": "(a+)+"}, {"default": SECRET}, {"properties": {"apiKey": {}}}):
        spec["inputSchema"] = {"type": "object", "properties": {"q": prop}}
        with contextlib.suppress(ValueError):
            assert runtime._spec(up, spec, SECRET) is None
    spec["inputSchema"] = {"type": "object", "$defs": {"ID": {"type": "integer"}},
                           "properties": {"id": {"$ref": "#/$defs/ID"}}}
    safe = runtime._spec(up, spec, SECRET)
    assert SECRET not in str(safe) and safe["inputSchema"]["properties"]["id"]["type"] == "integer"
    reply = {"content": [{"type": "text", "text": json.dumps({"value": SECRET, "password": "xyz"})},
                         {"type": "image", "data": SECRET}], "structuredContent": SECRET}
    output = runtime._output(reply, up)
    assert "xyz" not in str(output) and SECRET not in str(output) and "image" not in str(output)
    assert runtime._output({**reply, "isError": True}, up) == runtime._ERROR


async def test_known_vera_read_requires_exact_mcp_and_known_method(hub):
    hub.connector.project, hub.connector.slug = "vera", "room"
    spec = {"name": "room_tasks", "inputSchema": {"type": "object"}}
    assert runtime._spec(Upstream.of(hub.connector), spec, SECRET) is None
    hub.connector.url = "http://mcp:8000/mcp"
    assert runtime._spec(Upstream.of(hub.connector), spec, SECRET)
    for name in ("room_task_claim", "room_inbox", "room_post", "room_task_next"):
        assert runtime._spec(Upstream.of(hub.connector), {**spec, "name": name}, SECRET) is None


async def test_torrent_profile_preserves_complete_publisher_metadata(hub):
    publisher = {"name": "debian.iso", "provenance": "official_distribution"}
    data = {"results": [publisher, {"name": "x" * 6500}], "sources": [{"status": "timeout"}]}
    answer = runtime._output({"content": [{"type": "text", "text": json.dumps(data)}]},
                             Upstream.of(hub.connector), publisher_search=True)
    assert json.loads(answer["content"][0]["text"]) == {
        "results": [publisher], "sources": data["sources"],
    }
