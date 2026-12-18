"""H1: Duet и DOT входят в хаб по OAuth-гранту Веры на ресурс /hub/mcp, с правом «*»."""
from __future__ import annotations

import httpx
import pytest
from hub_support import HUB_KEY, FakeUpstream, router, row
from test_claude_ai_connector import _client, _connect, _tools, oauth_env  # noqa: F401
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth, agent_for_bearer
from vera_hub.calls import drain_calls
from vera_hub.upstreams import Registry
from vera_mcp.oauth_realms import requested_realm
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.oauth import (
    HUB,
    HUB_METADATA_PATH,
    HUB_RESOURCE,
    HUB_SCOPES,
    agent_by_grant,
    hub_actors,
)
from vera_shared.hub.repo_agents import create_agent


async def _hub_agent(name: str, allow: list[str], enabled: bool = True) -> None:
    async with get_session() as session:
        session.add(HubAgentRow(name=name, token_hash=name.ljust(64, "0"), token_prefix="oauth",
                                allow=allow, enabled=enabled))
        await session.commit()


def test_hub_realm_comes_from_resource_or_scope(monkeypatch):
    assert requested_realm(HUB_RESOURCE, None) == (HUB, HUB_SCOPES)
    assert requested_realm(None, HUB_SCOPES) == (HUB, HUB_SCOPES)
    assert hub_actors() == {"claude-duet", "dot"}
    monkeypatch.setenv("HUB_OAUTH_ACTORS", "dot")
    assert hub_actors() == {"dot"}


@pytest.mark.asyncio
async def test_hub_grant_finds_the_hub_agent_and_nothing_else(oauth_env, sqlite_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    await _hub_agent("claude-duet", ["*"])
    await _hub_agent("dot", ["*"], enabled=False)
    async with _client() as c:
        prm = (await c.get(HUB_METADATA_PATH)).json()
        assert prm["resource"] == HUB_RESOURCE and prm["scopes_supported"] == HUB_SCOPES
        hub = await _connect(c, HUB_RESOURCE)
        assert await _tools(c, "/mcp", hub["access_token"]) == 401, "грант хаба не открывает комнату"
        room = await _connect(c, "https://dima.veranda.my/mcp")
        dot = await _connect(c, HUB_RESOURCE, actor="dot")
        stranger = await _connect(c, HUB_RESOURCE, actor="someone")
    assert stranger.get("denied")
    agent = await agent_by_grant(hub["access_token"])
    assert agent is not None and agent.name == "claude-duet" and agent.allow == ["*"]
    assert await agent_by_grant(room["access_token"]) is None
    assert await agent_by_grant(dot["access_token"]) is None, "выключенный агент не входит"
    assert await agent_by_grant("nope") is None
    token = await create_agent("probe", ["sniffer"])
    assert (await agent_for_bearer(token)).name == "probe"
    assert (await agent_for_bearer(hub["access_token"])).name == "claude-duet"


@pytest.mark.asyncio
async def test_star_agent_sees_every_connector_and_gets_an_oauth_challenge(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    fakes = {"a.example": FakeUpstream(["search"]), "b.example": FakeUpstream(["send"])}
    rows = [row(1, "sniffer", "catalog", "https://a.example/mcp"),
            row(2, "personal", "telegram", "https://b.example/mcp")]

    async def loader():
        return rows

    async def lookup(token: str):
        return HubAgentRow(id=3, name="claude-duet", allow=["*"], tools_mode="full") \
            if token == "grant" else None

    async def touch(_id: int) -> None:
        return None

    app = build_app(Registry(loader=loader, http=router(fakes)), AgentAuth(lookup, touch),
                    background=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://hub") as c:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        listed = await c.post(MCP_PATH, json=body, headers={"Authorization": "Bearer grant"})
        denied = await c.post(MCP_PATH, json=body, headers={"Authorization": "Bearer nope"})
    await drain_calls()
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert names == {"sniffer__catalog__search", "personal__telegram__send"}
    assert denied.status_code == 401
    assert HUB_METADATA_PATH in denied.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_grant_needs_the_hub_resource_scope_live_access_and_a_listed_actor(sqlite_db):
    import json
    from datetime import UTC, datetime, timedelta

    from vera_shared.db.models_room_oauth import RoomOAuthGrant
    from vera_shared.db.oauth_grants import grant_hash

    await _hub_agent("claude-duet", ["*"])
    later, past = datetime.now(UTC) + timedelta(hours=1), datetime.now(UTC) - timedelta(minutes=1)
    cases = {
        "ok": ("access", "claude-duet", HUB_RESOURCE, HUB_SCOPES, later),
        "no-scope": ("access", "claude-duet", HUB_RESOURCE, ["room:read"], later),
        "room-resource": ("access", "claude-duet", "https://dima.veranda.my/mcp", HUB_SCOPES, later),
        "expired": ("access", "claude-duet", HUB_RESOURCE, HUB_SCOPES, past),
        "refresh": ("refresh", "claude-duet", HUB_RESOURCE, HUB_SCOPES, later),
        "unlisted": ("access", "codex", HUB_RESOURCE, HUB_SCOPES, later),
    }
    async with get_session() as session:
        for token, (kind, actor, resource, scopes, expires) in cases.items():
            session.add(RoomOAuthGrant(
                token_hash=grant_hash(token), kind=kind, client_id="c", actor=actor,
                data_json=json.dumps({"resource": resource, "scopes": scopes}),
                expires_at=expires, family_id="f", source_kind="agent"))
        await session.commit()
    assert (await agent_by_grant("ok")).name == "claude-duet"
    for token in cases.keys() - {"ok"}:
        assert await agent_by_grant(token) is None, token
