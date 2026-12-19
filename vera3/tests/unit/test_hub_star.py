"""H1: агент хаба с правом «*» (Duet и DOT, решение владельца #13026) видит все коннекторы."""
from __future__ import annotations

import httpx
import pytest
from hub_support import HUB_KEY, FakeUpstream, router, row
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.calls import drain_calls
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow


@pytest.mark.asyncio
async def test_star_agent_sees_every_connector(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    fakes = {"a.example": FakeUpstream(["search"]), "b.example": FakeUpstream(["send"])}
    rows = [row(1, "sniffer", "catalog", "https://a.example/mcp"),
            row(2, "personal", "telegram", "https://b.example/mcp")]

    async def loader():
        return rows

    async def lookup(token: str):
        return HubAgentRow(id=3, name="claude-duet", allow=["*"]) if token == "star" else None

    async def touch(_id: int) -> None:
        return None

    app = build_app(Registry(loader=loader, http=router(fakes)), AgentAuth(lookup, touch),
                    background=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://hub") as c:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        listed = await c.post(MCP_PATH, json=body, headers={"Authorization": "Bearer star"})
        denied = await c.post(MCP_PATH, json=body, headers={"Authorization": "Bearer nope"})
    await drain_calls()
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert names == {"sniffer__catalog__search", "personal__telegram__send"}
    assert denied.status_code == 401
