"""Repeated discovery on one connection sees newly configured upstreams."""
from __future__ import annotations

import httpx
import pytest
from hub_support import FakeUpstream, router, row
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow


@pytest.mark.asyncio
async def test_existing_dot_connection_discovers_added_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("vera_hub.calls.record_call", lambda *a, **kw: None)
    monkeypatch.setattr("vera_hub.rpc.record_call", lambda *a, **kw: None)
    monkeypatch.setattr("vera_hub.rpc.record_source", lambda *a, **kw: None)
    rows = [row(1, "vera", "wiki", "https://wiki.example/mcp")]
    fakes = {
        "wiki.example": FakeUpstream(["search"]),
        "torrent.example": FakeUpstream(["available_sources", "search_torrents"]),
    }
    agent = HubAgentRow(id=3, name="dot", allow=["*"])

    async def loader() -> list[HubUpstreamRow]:
        return rows

    async def lookup(token: str) -> HubAgentRow | None:
        return agent if token == "synthetic-oauth" else None

    async def touch(_id: int) -> None:
        return None

    reg = Registry(loader=loader, http=router(fakes))
    app = build_app(reg, AgentAuth(lookup, touch), background=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://hub",
            headers={"Authorization": "Bearer synthetic-oauth"},
        ) as client:
            async def rpc(method: str, params: dict | None = None) -> dict:
                response = await client.post(MCP_PATH, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                })
                assert response.status_code == 200
                return response.json()

            initialized = await rpc("initialize", {"protocolVersion": "2025-06-18"})
            assert initialized["result"]["capabilities"]["tools"] == {
                "listChanged": False,
            }
            before = await rpc("tools/list")
            assert {t["name"] for t in before["result"]["tools"]} == {
                "vera__wiki__search",
            }

            rows.append(row(2, "vera", "torrent", "https://torrent.example/mcp"))
            monkeypatch.setattr("vera_hub.upstreams.CONFIG_TTL_S", -1)
            after = await rpc("tools/list")
            torrent_names = {
                "vera__torrent__available_sources", "vera__torrent__search_torrents",
            }
            assert {t["name"] for t in after["result"]["tools"]} == {
                "vera__wiki__search", *torrent_names,
            }
            for name, arguments in (
                ("vera__torrent__available_sources", {}),
                ("vera__torrent__search_torrents", {
                    "query": "Big Buck Bunny", "limit": 1,
                }),
            ):
                result = await rpc("tools/call", {"name": name, "arguments": arguments})
                assert "result" in result
                assert result["result"]["content"][0]["text"].startswith("called ")
            expected_calls = ["available_sources", "search_torrents"]
            assert fakes["torrent.example"].calls() == expected_calls

            agent.allow = ["vera/wiki"]
            revoked = await rpc("tools/list")
            assert not torrent_names & {t["name"] for t in revoked["result"]["tools"]}
            denied = await rpc("tools/call", {
                "name": "vera__torrent__available_sources",
            })
            assert denied["error"]["code"] == -32602
            assert fakes["torrent.example"].calls() == expected_calls
    finally:
        await reg.close()
