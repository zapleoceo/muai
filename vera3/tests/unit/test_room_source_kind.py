"""Род автора события (079): явный параметр, род токена через MCP, сервисные писатели."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from room_kit import ROUTING
from room_rpc_kit import enrolled_instance
from sqlalchemy import select
from vera_mcp.room_oauth import RESOURCE, RoomOAuthProvider
from vera_mcp.room_source_kind import parse_source_kinds, static_source_kind
from vera_mcp.server import build_app
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import watchdog
from vera_shared.room.source_kind import current_source_kind, writing_as
from vera_shared.room.task_events import record_event
from vera_shared.room.watchdog_rules import Action

ROOM_CLAUDE = "room-claude-0123456789-0123456789"
ROOM_SMOKE = "room-smoke-abcdefghij-abcdefghij"
OAUTH_KEY = "".join(('unit-tes', 't-room-k', 'ey-not-p', 'roductio', 'n-012345', '6789'))
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def _kinds(get_session, task_id: str) -> list[tuple[str | None, str | None]]:
    async with get_session() as s:
        rows = await s.execute(select(RoomTaskEventRow.agent, RoomTaskEventRow.source_kind)
                               .where(RoomTaskEventRow.task_id == task_id)
                               .order_by(RoomTaskEventRow.id))
        return [tuple(r) for r in rows.all()]


@pytest.mark.asyncio
async def test_record_event_takes_explicit_then_context_then_null(sqlite_db):
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="T-1", kind="progress", agent="a")
        with writing_as("test"):
            await record_event(s, room="main", task_id="T-1", kind="progress", agent="b")
            await record_event(s, room="main", task_id="T-1", kind="progress", agent="c",
                               source_kind="human")
        with pytest.raises(ValueError, match="unknown source kind"):
            await record_event(s, room="main", task_id="T-1", kind="progress",
                               source_kind="robot")
    assert current_source_kind() is None
    assert await _kinds(sqlite_db, "T-1") == [("a", None), ("b", "test"), ("c", "human")]


@pytest.mark.asyncio
async def test_watchdog_writes_as_service(sqlite_db):
    row = RoomTaskRow(room="main", task_id="T-2", title="T-2", fencing_token=3)
    async with sqlite_db() as s:
        await watchdog._apply(s, row, Action(kind="lease_expired", text="x"), None)
    assert await _kinds(sqlite_db, "T-2") == [(None, "service")]


def test_static_kinds_parse_and_default_to_agent():
    env = {"ROOM_SOURCE_KINDS": "smoke:test, ops:service"}
    assert parse_source_kinds(env["ROOM_SOURCE_KINDS"]) == {"smoke": "test", "ops": "service"}
    assert static_source_kind("smoke", env) == "test"
    assert static_source_kind("claude", env) == "agent"
    assert static_source_kind("smoke", {}) == "agent"
    for broken in ("smoke", "smoke:robot", ":test"):
        with pytest.raises(ValueError):
            parse_source_kinds(broken)
    assert static_source_kind("smoke", {"ROOM_SOURCE_KINDS": "smoke:robot"}) == "agent"


@asynccontextmanager
async def _client():
    app = build_app()
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                  base_url="http://t") as c):
        yield c


async def _open(c: httpx.AsyncClient, token: str, task_id: str, instance: str | None = None) -> None:
    handle = instance or await enrolled_instance(c, token)
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "room_task_open", "arguments": {"task_id": task_id, "instance": handle, **ROUTING}}}
    r = await c.post("/mcp", json=rpc, headers={**HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and r.json()["result"].get("isError") is not True, r.text
    assert r.json()["result"]["structuredContent"]["created"]


@pytest.mark.asyncio
async def test_static_room_token_role_reaches_the_journal(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_CLAUDE},smoke:{ROOM_SMOKE}")
    monkeypatch.setenv("ROOM_SOURCE_KINDS", "smoke:test")
    async with _client() as c:
        await _open(c, ROOM_CLAUDE, "T-agent")
        await _open(c, ROOM_SMOKE, "T-smoke")
    assert await _kinds(sqlite_db, "T-agent") == [("claude", "agent")]
    assert await _kinds(sqlite_db, "T-smoke") == [("smoke", "test")]


@pytest.mark.asyncio
async def test_oauth_grant_role_survives_exchange_and_refresh(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("ROOM_OAUTH_ACTORS", "dot")
    monkeypatch.setenv("ROOM_OAUTH_KEY", OAUTH_KEY)
    monkeypatch.setenv("INTERNAL_SECRET", "test-internal-secret")
    verifier = "test-verifier-" + "a" * 64
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    internal = {"X-Internal-Secret": "test-internal-secret"}
    async with _client() as c:
        cred = (await c.post("/register", json={
            "redirect_uris": ["https://chatgpt.com/oauth/callback"], "client_name": "t",
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "scope": "room:read room:write"})).json()
        started = await c.get("/authorize", params={
            "response_type": "code", "client_id": cred["client_id"],
            "redirect_uri": "https://chatgpt.com/oauth/callback",
            "code_challenge": challenge, "code_challenge_method": "S256",
            "state": "s", "scope": "room:read room:write", "resource": RESOURCE},
            follow_redirects=False)
        ticket = parse_qs(urlparse(started.headers["location"]).query)["ticket"][0]
        bad = await c.post("/oauth/internal/consent", headers=internal,
                           json={"ticket": ticket, "actor": "dot", "source_kind": "robot"})
        assert bad.status_code == 400
        approved = await c.post("/oauth/internal/consent", headers=internal,
                                json={"ticket": ticket, "actor": "dot", "source_kind": "test"})
        code = parse_qs(urlparse(approved.json()["redirect_uri"]).query)["code"][0]
        secret = {"client_id": cred["client_id"], "client_secret": cred["client_secret"]}
        first = (await c.post("/token", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": "https://chatgpt.com/oauth/callback", "resource": RESOURCE,
            **secret})).json()
        refreshed = (await c.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": first["refresh_token"],
            "resource": RESOURCE, **secret})).json()
        grant = await RoomOAuthProvider().load_access_token(refreshed["access_token"])
        assert (grant.subject, grant.source_kind) == ("dot", "test")
        await _open(c, refreshed["access_token"], "T-oauth")
    assert await _kinds(sqlite_db, "T-oauth") == [("dot", "test")]


@pytest.mark.asyncio
async def test_parallel_requests_keep_their_own_kind_and_reset_the_context(
        monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_CLAUDE},smoke:{ROOM_SMOKE}")
    monkeypatch.setenv("ROOM_SOURCE_KINDS", "smoke:test")
    calls = [(ROOM_SMOKE if i % 2 else ROOM_CLAUDE, f"T-par-{i}") for i in range(12)]
    async with _client() as c:
        actors = {tok: await enrolled_instance(c, tok) for tok in (ROOM_CLAUDE, ROOM_SMOKE)}
        await asyncio.gather(*(_open(c, token, task_id, actors[token]) for token, task_id in calls))
        assert current_source_kind() is None
    for token, task_id in calls:
        expected = ("smoke", "test") if token == ROOM_SMOKE else ("claude", "agent")
        assert await _kinds(sqlite_db, task_id) == [expected]


@pytest.mark.asyncio
async def test_a_tool_argument_cannot_set_the_kind(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_CLAUDE}")
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "room_task_open",
        "arguments": {"task_id": "T-forged", "source_kind": "service", **ROUTING}}}
    async with _client() as c:
        rpc["params"]["arguments"]["instance"] = await enrolled_instance(c, ROOM_CLAUDE)
        r = await c.post("/mcp", json=rpc,
                         headers={**HEADERS, "Authorization": f"Bearer {ROOM_CLAUDE}"})
    assert r.status_code == 200
    assert "required" not in r.json()["result"].get("structuredContent", {})
    assert await _kinds(sqlite_db, "T-forged") in ([], [("claude", "agent")])


@pytest.mark.asyncio
async def test_client_cannot_pick_its_kind_in_registration_or_authorize(
        monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("ROOM_OAUTH_ACTORS", "dot")
    monkeypatch.setenv("ROOM_OAUTH_KEY", OAUTH_KEY)
    monkeypatch.setenv("INTERNAL_SECRET", "test-internal-secret")
    verifier = "test-verifier-" + "b" * 64
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    async with _client() as c:
        cred = (await c.post("/register", json={
            "redirect_uris": ["https://chatgpt.com/oauth/callback"], "client_name": "t",
            "token_endpoint_auth_method": "client_secret_post", "source_kind": "human",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "scope": "room:read room:write"})).json()
        started = await c.get("/authorize", params={
            "response_type": "code", "client_id": cred["client_id"],
            "redirect_uri": "https://chatgpt.com/oauth/callback",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s",
            "scope": "room:read room:write", "resource": RESOURCE, "source_kind": "service"},
            follow_redirects=False)
        ticket = parse_qs(urlparse(started.headers["location"]).query)["ticket"][0]
        approved = await c.post("/oauth/internal/consent",
                                headers={"X-Internal-Secret": "test-internal-secret"},
                                json={"ticket": ticket, "actor": "dot"})
        code = parse_qs(urlparse(approved.json()["redirect_uri"]).query)["code"][0]
        token = (await c.post("/token", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": "https://chatgpt.com/oauth/callback", "resource": RESOURCE,
            "client_id": cred["client_id"], "client_secret": cred["client_secret"]})).json()
    grant = await RoomOAuthProvider().load_access_token(token["access_token"])
    assert grant.source_kind == "agent"
