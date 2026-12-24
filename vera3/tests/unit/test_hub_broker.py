"""H1 + Брокер: коннектор `aib/broker` поверх AIbroker `/management/*` (T1 §18.2).

Проверки по списку DOT: только нужные скоупы, ни ключа, ни текста провайдера наружу, запись
выключена по умолчанию, доступ по правам агента через хаб.
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from hub_support import HUB_KEY, row
from vera_hub import upstreams
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.broker_mcp import KEY_ENV, BrokerConnector, main, serve
from vera_hub.broker_shapes import shape
from vera_hub.broker_tools import READ_TOOLS, WRITE_TOOLS
from vera_hub.calls import drain_calls
from vera_hub.upstream_stdio import StdioUpstream
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow

KEY = "ab" * 32
LEAK = "sk-provider-LEAK-0123456789"
SRC = Path(__file__).resolve().parents[2] / "services" / "mcp-hub" / "src"

USAGE = {"scope": "owner", "from": "2026-12-01", "to": "2026-12-19", "currency": "USD",
         "subscription_cost_usd": None, "account_email": "owner@example.com",
         "coverage": {"api": {"first": "2026-01-01T00:00:00Z", "last": None, "raw": LEAK}},
         "total": {"requests": 3, "cost_usd": 0.25, "tokens_in": 10, "cache_hit_ratio": None,
                   "provider_error": LEAK},
         "by_project": [{"project": "vera", "requests": 3, "cost_usd": 0.25, "key": KEY}],
         "by_capability": [], "by_day": [{"day": "2026-12-19", "requests": 3}]}
HEALTH = {"providers": {"groq": {"keys": 2, "usable": 1, "cooldown": 0, "dead": 1,
                                 "spend_today_usd": 0.1, "last_error": LEAK, "api_key": KEY}}}
QUEUE = {"name": "chat-fast", "kind": "system", "active_version": 2, "owner_project_id": 7,
         "versions": [{"version": 2, "status": "active", "capability": "chat",
                       "steps": [{"provider": "groq", "timeout_ms": 5000, "secret": KEY}],
                       "deadline_ms": 9000, "run_deadline_ms": 39000, "note": LEAK, "created_by": "console:owner",
                       "problems": []}]}


class FakeBroker:
    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status, self.body = status, body
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.body is not None or self.status != 200:
            return httpx.Response(self.status, json=self.body)
        path = request.url.path
        if path == "/management/usage":
            return httpx.Response(200, json=USAGE)
        if path == "/management/health":
            return httpx.Response(200, json=HEALTH)
        if path.startswith("/management/queues"):
            return httpx.Response(200, json=[QUEUE] if path == "/management/queues" else QUEUE)
        return httpx.Response(404, json={"detail": "Not Found"})


def connector(fake: FakeBroker, writes: bool = False) -> BrokerConnector:
    return BrokerConnector(KEY, writes=writes, transport=httpx.MockTransport(fake))


async def call(conn: BrokerConnector, name: str, args: dict[str, Any] | None = None) -> dict:
    reply = await conn.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": args or {}}})
    assert reply is not None
    return reply["result"]


@pytest.mark.asyncio
async def test_default_tools_need_only_read_scopes():
    """Скоупы ключа хаба в AIbroker — usage:read и queues:read, ничего сверх."""
    fake = FakeBroker()
    conn = connector(fake)
    assert {t.scope for t in READ_TOOLS} == {"usage:read", "queues:read"}
    assert set(conn.tools) == {t.name for t in READ_TOOLS}
    for tool in READ_TOOLS:
        args = {"name": "chat-fast"} if "name" in tool.schema["properties"] else {}
        assert not (await call(conn, tool.name, args))["isError"], tool.name
    assert {r.method for r in fake.requests} == {"GET"}
    assert all(r.headers["x-console-key"] == KEY for r in fake.requests)
    assert all(r.url.host == "aib.zapleo.com" and r.url.scheme == "https" for r in fake.requests)
    forbidden = await call(connector(FakeBroker(403)), "usage")
    assert forbidden["isError"] and "usage:read" in forbidden["content"][0]["text"]


@pytest.mark.asyncio
async def test_no_key_or_provider_text_reaches_agent():
    conn = connector(FakeBroker())
    results = [await call(conn, "usage"), await call(conn, "health"),
               await call(conn, "queue", {"name": "chat-fast"}), await call(conn, "queues")]
    for status in (401, 500, 502, 503):
        results.append(await call(connector(FakeBroker(status, {"detail": LEAK, "key": KEY})),
                                  "usage"))
    results.append(await call(connector(FakeBroker(422, {"detail": {"problems": ["step 1: x"],
                                                                     "raw": LEAK}})),
                              "queue_stats", {"name": "chat-fast"}))
    dumped = json.dumps(results)
    assert LEAK not in dumped and KEY not in dumped and "owner@example.com" not in dumped
    assert "owner_project_id" not in dumped and "console:owner" not in dumped
    assert results[0]["structuredContent"]["total"] == {"requests": 3, "cost_usd": 0.25,
                                                       "tokens_in": 10}
    assert results[1]["structuredContent"]["providers"]["groq"]["dead"] == 1
    assert json.loads(results[-1]["content"][0]["text"])["problems"] == ["step 1: x"]
    assert KEY not in repr(conn)


@pytest.mark.asyncio
async def test_write_tools_off_by_default():
    fake = FakeBroker()
    conn = connector(fake)
    listed = await conn.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names.isdisjoint({t.name for t in WRITE_TOOLS})
    refused = await call(conn, "queue_activate", {"name": "chat-fast", "version": 2})
    assert refused["isError"] and "off" in refused["content"][0]["text"]
    assert fake.requests == []
    on = connector(fake, writes=True)
    assert (await call(on, "queue_rollback", {"name": "chat-fast"}))["isError"]  # `to` обязателен
    done = await call(on, "queue_rollback", {"name": "chat-fast", "to": 1})
    assert not done["isError"] and fake.requests[-1].method == "POST"
    assert json.loads(fake.requests[-1].content) == {"to": 1}
    assert {t.scope for t in WRITE_TOOLS} == {"queues:write"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("queue", {"name": "../usage"}), ("queue", {}), ("queue_stats", {"name": "q", "hours": 0}),
    ("queue_stats", {"name": "q", "hours": True}), ("usage", {"from": "yesterday"}),
    ("usage", {"to": 5}), ("health", {"extra": 1}), ("nope", {})])
async def test_bad_arguments_never_reach_broker(name, args):
    fake = FakeBroker()
    assert (await call(connector(fake), name, args))["isError"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_missing_key_and_unreachable_broker_are_honest():
    no_key = BrokerConnector("short", transport=httpx.MockTransport(FakeBroker()))
    assert KEY_ENV in (await call(no_key, "usage"))["content"][0]["text"]

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    conn = BrokerConnector(KEY, transport=httpx.MockTransport(down))
    assert "did not answer" in (await call(conn, "health"))["content"][0]["text"]
    odd = await call(connector(FakeBroker(200, ["not", "an", "object"])), "usage")
    assert odd["isError"] and "shape" in odd["content"][0]["text"]
    assert await conn.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert "error" in await conn.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    bad = await conn.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "usage", "arguments": [1]}})
    assert bad["error"]["code"] == -32602
    assert shape({"a": 1, "b": True}, ("map", "int")) == {"a": 1}


class _InProcess:
    """Клиент апстрима хаба, который вместо stdio-процесса зовёт коннектор напрямую."""

    def __init__(self, conn: BrokerConnector) -> None:
        self.conn = conn

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        reply = await self.conn.handle({"jsonrpc": "2.0", "id": 1, "method": method,
                                        "params": params})
        return reply["result"]

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_per_agent_access_through_hub(monkeypatch):
    """Duet и DOT (`*`) видят и зовут Брокер через хаб; агент с одним `aib/video` — нет."""
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    fake = FakeBroker()
    monkeypatch.setattr(upstreams, "_build", lambda up, http: _InProcess(connector(fake)))
    rows = [row(1, "aib", "broker", "", transport="stdio",
                command=["python", "-m", "vera_hub.broker_mcp"])]
    agents = {"star": HubAgentRow(id=1, name="dot", allow=["*"]),
              "video": HubAgentRow(id=2, name="probe", allow=["aib/video"])}

    async def loader():
        return rows

    async def lookup(token: str):
        return agents.get(token)

    async def touch(_id: int) -> None:
        return None

    app = build_app(Registry(loader=loader), AgentAuth(lookup, touch), background=False)
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    usage = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "aib__broker__usage", "arguments": {}}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub") as c:
        star = {"Authorization": "Bearer star"}
        video = {"Authorization": "Bearer video"}
        star_tools = (await c.post(MCP_PATH, json=listing, headers=star)).json()["result"]["tools"]
        video_tools = (await c.post(MCP_PATH, json=listing, headers=video)).json()["result"]["tools"]
        called = (await c.post(MCP_PATH, json=usage, headers=star)).json()
        denied = (await c.post(MCP_PATH, json=usage, headers=video)).json()
    await drain_calls()
    assert {t["name"] for t in star_tools} == {f"aib__broker__{t.name}" for t in READ_TOOLS}
    assert video_tools == []
    assert called["result"]["structuredContent"]["by_project"][0]["project"] == "vera"
    assert denied["error"]["message"].startswith("unknown tool")
    assert len(fake.requests) == 1


@pytest.mark.asyncio
async def test_stdio_process_speaks_mcp_without_key():
    """Тот же модуль, что хаб запускает на проде, отдельным процессом; ключа нет — честный отказ."""
    boot = f"import sys; sys.path.insert(0, {str(SRC)!r}); from vera_hub.broker_mcp import main; main()"
    # Windows без SYSTEMROOT не поднимает asyncio в дочернем процессе; на Linux (CI) пусто
    windows = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
    client = StdioUpstream([sys.executable, "-c", boot], windows)
    try:
        tools = (await client.request("tools/list", {}))["tools"]
        assert {t["name"] for t in tools} == {t.name for t in READ_TOOLS}
        result = await client.request("tools/call", {"name": "usage", "arguments": {}})
        assert result["isError"] and KEY_ENV in result["content"][0]["text"]
    finally:
        await client.close()


def test_writes_flag_is_opt_in(monkeypatch):
    seen: list[BrokerConnector] = []

    async def fake_serve(conn: BrokerConnector) -> None:
        seen.append(conn)

    monkeypatch.setattr("vera_hub.broker_mcp.serve", fake_serve)
    monkeypatch.setenv(KEY_ENV, KEY)
    main([])
    main(["--allow-writes"])
    assert "queue_activate" not in seen[0].tools and "queue_activate" in seen[1].tools


@pytest.mark.asyncio
async def test_serve_answers_line_by_line(monkeypatch, capsys):
    lines = "\n".join([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}), "not json",
                       json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                       json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize"})]) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(lines))
    await serve(connector(FakeBroker()))
    replies = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert sorted(r["id"] for r in replies) == [1, 2]
    assert next(r for r in replies if r["id"] == 2)["result"]["serverInfo"]["name"] == "vera-broker"
