"""Общие заготовки тестов H2: хаб в памяти с агентами режима каталога."""
from __future__ import annotations

from typing import Any

import httpx
import pytest
from hub_support import HUB_KEY, SECRET, FakeUpstream, router, row
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.calls import drain_calls
from vera_hub.meta import MetaTools
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow, HubCategoryRow

CATS = [HubCategoryRow(id="money", title="Деньги", sort=30),
        HubCategoryRow(id="projects", title="Проекты", sort=50)]


class Hub:
    """Хаб в памяти: агенты меняются между вызовами, как правка владельца в пульте."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, catalog_mode: str | None = "on",
                 cache: str | None = None) -> None:
        monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
        if catalog_mode is None:
            monkeypatch.delenv("HUB_CATALOG_MODE", raising=False)
        else:
            monkeypatch.setenv("HUB_CATALOG_MODE", catalog_mode)
        if cache is None:
            monkeypatch.delenv("HUB_RESPONSE_CACHE", raising=False)
        else:
            monkeypatch.setenv("HUB_RESPONSE_CACHE", cache)
        self.calls: list[dict[str, Any]] = []

        async def fake_insert(fields: dict[str, Any]) -> None:
            self.calls.append(fields)
        monkeypatch.setattr("vera_hub.calls.insert_call", fake_insert)
        from vera_shared.hub.secrets import seal
        self.fakes = {"fin.example": FakeUpstream(["balance", "pay"], read_only=frozenset({"balance"})),
                      "cat.example": FakeUpstream(["search"], read_only=frozenset({"search"}))}
        self.rows = [
            row(1, "vera", "finance", "https://fin.example/mcp", category_id="money",
                summary="Счета и операции", direct_for=["остатки"], health="ok", tool_count=2,
                auth_kind="bearer", secret_enc=seal(SECRET)),
            row(2, "sniffer", "catalog", "https://cat.example/mcp", category_id="projects",
                summary="Каталог объявлений", health="ok", tool_count=1),
            row(3, "sim", "core", "", enabled=False, category_id="projects", summary="SIM"),
        ]
        self.agents = {"fin": HubAgentRow(id=1, name="finance", allow=["vera", "sniffer"],
                                          tools_mode="catalog", enabled=True),
                       "dsp": HubAgentRow(id=2, name="dispatcher", allow=["sniffer"],
                                          tools_mode="catalog", enabled=True),
                       "duet": HubAgentRow(id=3, name="claude-duet", allow=["*"],
                                           tools_mode="full", enabled=True)}

        async def loader():
            return self.rows

        async def lookup(token: str):
            return self.agents.get(token)

        async def rights(agent_id: int):
            return next((a for a in self.agents.values() if a.id == agent_id and a.enabled), None)

        async def cats():
            return CATS

        async def touch(_id: int) -> None:
            return None

        reg = Registry(loader=loader, http=router(self.fakes))
        app = build_app(reg, AgentAuth(lookup, touch), background=False,
                        meta=lambda r, c: MetaTools(r, c, rights=rights, categories=cats, rows=loader))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub")

    async def rpc(self, token: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        r = await self.client.post(MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                   "params": params or {}},
                                   headers={"Authorization": f"Bearer {token}"})
        await drain_calls()
        return r.json()

    async def tool(self, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return await self.rpc(token, "tools/call", {"name": tool, "arguments": arguments})
