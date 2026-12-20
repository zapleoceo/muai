"""Acceptance model only. Real Vera Hub over ASGI, simulated personal service, no QR or network."""

import asyncio
import json

import pytest
import pytest_asyncio
from hub_lazy_support import Hub
from hub_support import FakeUpstream, row
from vera_shared.db.models_hub import HubAgentRow

pytestmark = pytest.mark.asyncio
PREFIX = "personal__zalo__"
MARKER = "synthetic-private-marker"


class PersonalDouble(FakeUpstream):
    """A proposed, fail-closed contract. No adapter, login, storage or Zalo endpoints."""

    def __init__(self):
        tools = ["status", "chats", "history"]
        super().__init__(tools, read_only=frozenset(tools))
        self.provider_approved = False  # No provider approval by default.
        self.state = "unsupported"
        self.generation = 0
        self.session = None
        self.allowed: set[str] = set()
        self.local: dict[str, list[str]] = {}
        self.reads: list[str] = []
        self.started, self.resume = asyncio.Event(), asyncio.Event()
        self.resume.set()

    def reset(self, state: str) -> None:
        self.generation += 1
        self.state = state
        self.session = None
        self.allowed.clear()
        self.local.clear()

    def begin(self) -> int:
        self.reset("pending" if self.provider_approved else "unsupported")
        return self.generation

    def finish(self, attempt: int, decision: str) -> None:
        if self.state != "pending" or attempt != self.generation:
            return
        if not self.provider_approved or decision != "confirmed":
            self.reset("reconnect")
            return
        self.session = MARKER
        self.state = "connected"

    def permit(self, *chats: str) -> None:
        assert self.state == "connected"
        self.generation += 1
        self.allowed = set(chats)
        self.local = {k: v for k, v in self.local.items() if k in self.allowed}

    def revoke(self) -> None:
        self.reset("revoked")

    async def read(self, tool: str, args: dict) -> str | list[str] | None:
        if self.state == "connected" and not self.provider_approved:
            self.reset("reconnect")
        if tool == "status" and not args:
            return self.state
        if self.state != "connected" or not self.session:
            return None
        if tool == "chats" and not args:
            return sorted(self.allowed)
        if tool != "history" or set(args) != {"chat"}:
            return None
        chat = args["chat"]
        if not isinstance(chat, str) or chat not in self.allowed:
            return None
        revision = self.generation
        self.reads.append(chat)
        self.started.set()
        await self.resume.wait()
        if revision != self.generation or not self.provider_approved:
            return None
        self.local[chat] = ["event-1", "event-2"]
        return self.local[chat]

    async def __call__(self, request):
        msg = json.loads(request.content)
        if msg.get("method") != "tools/call":
            return await super().__call__(request)
        self.requests.append(request)
        p = msg["params"]
        data = await self.read(p["name"], p.get("arguments", {}))
        result = {"isError": data is None, "content": [{"type": "text", "text": json.dumps(data)}]}
        return self._reply({"jsonrpc": "2.0", "id": msg["id"], "result": result})


@pytest_asyncio.fixture
async def personal_hub(monkeypatch):
    hub, stub = Hub(monkeypatch, cache="on"), PersonalDouble()
    hub.rows[:] = [row(5, "personal", "zalo", "https://zalo.invalid/mcp",
                       health="ok", tool_count=3, cache_ttl_s=300)]
    hub.fakes.clear()
    hub.fakes["zalo.invalid"] = stub
    hub.agents["reader"] = HubAgentRow(id=7, name="reader", enabled=True, tools_mode="catalog",
                                       allow=["personal/zalo"])

    async def call(tool, **arguments):
        reply = await hub.tool("reader", "hub_call", name=PREFIX + tool, arguments=arguments)
        assert MARKER not in json.dumps(reply)
        result = reply["result"]
        assert result["_meta"]["vera.hub"]["cache"] == "miss"
        value = json.loads(result["content"][0]["text"])
        assert result["isError"] is (value is None)
        return value

    async with hub.client:
        yield hub, stub, call
    assert MARKER not in json.dumps(hub.calls)
    assert not any(c["status"] == "cache_hit" for c in hub.calls)


def confirmed(stub: PersonalDouble) -> None:
    stub.provider_approved = True
    stub.finish(stub.begin(), "confirmed")


async def test_no_scope_pending_refused_expired_and_stale_retry(personal_hub):
    _, stub, call = personal_hub
    stub.finish(stub.begin(), "confirmed")
    assert await call("status") == "unsupported"
    assert await call("history", chat="A") is None
    stub.provider_approved = True
    for decision in ("refused", "expired"):
        attempt = stub.begin()
        assert await call("status") == "pending"
        assert await call("chats") is None
        assert await call("history", chat="A") is None
        stub.finish(attempt, decision)
        assert await call("status") == "reconnect"
        assert await call("history", chat="A") is None
        assert stub.begin() != attempt
        stub.finish(attempt, "confirmed")
        assert await call("status") == "pending"
    assert stub.session is None and not stub.reads


async def test_confirm_then_provider_withdrawal(personal_hub, caplog):
    _, stub, call = personal_hub
    stub.provider_approved = True
    pending = stub.begin()
    stub.provider_approved = False
    stub.finish(pending, "confirmed")
    assert await call("status") == "reconnect" and stub.session is None
    confirmed(stub)
    assert await call("status") == "connected"
    stub.permit("A")
    assert await call("history", chat="A") == ["event-1", "event-2"]
    stub.provider_approved = False
    assert await call("history", chat="A") is None
    assert await call("status") == "reconnect"
    assert stub.session is None and not stub.local and stub.reads == ["A"]
    assert MARKER not in caplog.text


async def test_explicit_chat_and_agent_permissions(personal_hub):
    hub, stub, call = personal_hub
    confirmed(stub)
    assert await call("chats") == []
    assert await call("history", chat="A") is None
    stub.permit("A")
    assert await call("chats") == ["A"]
    assert await call("history", chat="B") is None
    assert await call("history", chat="A") == ["event-1", "event-2"]
    stub.permit()
    assert await call("history", chat="A") is None
    assert await call("chats") == [] and not stub.local
    assert stub.reads == ["A"]
    stub.permit("A")
    before = len(stub.calls())
    hub.agents["reader"].allow = []
    denied = await hub.tool("reader", "hub_call", name=PREFIX + "history", arguments={"chat": "A"})
    assert denied["error"]["code"] == -32602 and len(stub.calls()) == before


async def test_revoke_drops_pending_read_and_clears_twice(personal_hub):
    _, stub, call = personal_hub
    confirmed(stub)
    stub.permit("A")
    assert await call("history", chat="A") and stub.local
    stub.started.clear()
    stub.resume.clear()
    pending = asyncio.create_task(call("history", chat="A"))
    try:
        await asyncio.wait_for(stub.started.wait(), timeout=2)
        stub.revoke()
    finally:
        stub.resume.set()
    assert await pending is None
    assert await call("history", chat="A") is None
    assert await call("chats") is None
    assert stub.reads == ["A", "A"] and not stub.local
    stub.revoke()
    assert await call("status") == "revoked"
    assert stub.session is None and not stub.local and not stub.allowed
    confirmed(stub)
    assert await call("chats") == []
    assert await call("history", chat="A") is None


async def test_read_only_surface(personal_hub):
    hub, stub, call = personal_hub
    confirmed(stub)
    stub.permit("A")
    listed = (await hub.rpc("duet", "tools/list"))["result"]["tools"]
    assert {t["name"] for t in listed} == {PREFIX + t for t in ("status", "chats", "history")}
    assert all(t["annotations"]["readOnlyHint"] for t in listed)
    assert await call("send") is None
    assert await call("history", chat="A", send=True) is None
    assert not stub.reads
