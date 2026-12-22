"""claude.ai как коннектор: публичный клиент DCR, два ресурса (память и комната)."""
from __future__ import annotations

import base64
import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from mcp.server.auth.provider import (
    AuthorizeError,
    OAuthClientInformationFull,
    RegistrationError,
)
from pydantic import AnyUrl
from sqlalchemy import update
from vera_mcp.oauth_models import RoomOAuthGrant
from vera_mcp.oauth_realms import MEMORY_RESOURCE, requested_realm
from vera_mcp.room_oauth import RESOURCE, RoomOAuthProvider
from vera_mcp.room_oauth_grant import grant_hash
from vera_mcp.server import build_app
from vera_shared.db.engine import get_session

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
SECRET = "test-internal-secret"
MCP_HEADERS = {"Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


@pytest.fixture
def oauth_env(monkeypatch):
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("ROOM_OAUTH_ACTORS", "dot,claude-duet")
    monkeypatch.setenv("MEMORY_OAUTH_ACTORS", "claude-duet")
    monkeypatch.setenv("ROOM_OAUTH_REDIRECT_HOSTS", "chatgpt.com,claude.ai")
    monkeypatch.setenv("ROOM_OAUTH_KEY", "unit-test-room-key-not-production-0123456789")
    monkeypatch.setenv("INTERNAL_SECRET", SECRET)
    monkeypatch.setenv("ROOM_TOKENS", "claude:" + "r" * 40)
    monkeypatch.setenv("MCP_TOKENS", "claude:" + "m" * 40)


@asynccontextmanager
async def _client():
    app = build_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c


def _pkce() -> tuple[str, str]:
    verifier = "claude-verifier-" + "b" * 60
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


async def _connect(c: httpx.AsyncClient, resource: str, actor: str = "claude-duet") -> dict:
    """Полный путь claude.ai: DCR без секрета → authorize → согласие → токен по PKCE."""
    reg = await c.post("/register", json={
        "redirect_uris": [CALLBACK], "client_name": "Claude",
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    assert "client_secret" not in reg.json() or not reg.json()["client_secret"]
    verifier, challenge = _pkce()
    started = await c.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "state": "s1", "resource": resource}, follow_redirects=False)
    assert started.status_code in (302, 303), started.text
    ticket = parse_qs(urlparse(started.headers["location"]).query)["ticket"][0]
    approved = await c.post("/oauth/internal/consent", json={"ticket": ticket, "actor": actor},
                            headers={"X-Internal-Secret": SECRET})
    if approved.status_code != 200:
        return {"denied": True, "client_id": client_id}
    code = parse_qs(urlparse(approved.json()["redirect_uri"]).query)["code"][0]
    token = await c.post("/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
        "client_id": client_id, "code_verifier": verifier, "resource": resource})
    assert token.status_code == 200, token.text
    return {**token.json(), "client_id": client_id}


def _bearer(token: str) -> dict:
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


async def _tools(c: httpx.AsyncClient, path: str, token: str) -> set[str] | int:
    r = await c.post(path, json=LIST, headers=_bearer(token))
    if r.status_code != 200:
        return r.status_code
    return {t["name"] for t in r.json()["result"]["tools"]}


@pytest.mark.asyncio
async def test_discovery_offers_public_clients_and_a_memory_resource(oauth_env, sqlite_db):
    async with _client() as c:
        meta = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert "none" in meta["token_endpoint_auth_methods_supported"]
        assert meta["code_challenge_methods_supported"] == ["S256"]
        assert "client_id_metadata_document_supported" not in meta
        prm = (await c.get("/.well-known/oauth-protected-resource/mcp/memory")).json()
        assert prm["resource"] == MEMORY_RESOURCE
        assert prm["scopes_supported"] == ["memory:read", "memory:write"]
        assert prm["authorization_servers"] == [meta["issuer"]]
        challenge = await c.post("/mcp/memory", json=LIST, headers=MCP_HEADERS)
        assert challenge.status_code == 401
        assert "oauth-protected-resource/mcp/memory" in challenge.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_memory_grant_opens_memory_only(oauth_env, sqlite_db):
    async with _client() as c:
        tokens = await _connect(c, MEMORY_RESOURCE)
        tools = await _tools(c, "/mcp/memory", tokens["access_token"])
        assert {"search", "sql_query", "remember"} <= tools and "room_inbox" not in tools
        assert await _tools(c, "/mcp", tokens["access_token"]) == 401

        refreshed = await c.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
            "client_id": tokens["client_id"], "resource": MEMORY_RESOURCE})
        assert refreshed.status_code == 200, refreshed.text
        new = refreshed.json()
        assert await _tools(c, "/mcp/memory", tokens["access_token"]) == 401
        reuse = await c.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
            "client_id": tokens["client_id"]})
        assert reuse.status_code == 400
        assert isinstance(await _tools(c, "/mcp/memory", new["access_token"]), set)

        # SDK 2.3 требует поле client_secret в /revoke даже у публичного клиента
        revoked = await c.post("/revoke", data={"token": new["refresh_token"],
                                                "client_id": tokens["client_id"],
                                                "client_secret": ""})
        assert revoked.status_code == 200
        assert await _tools(c, "/mcp/memory", new["access_token"]) == 401


@pytest.mark.asyncio
async def test_room_grant_for_the_same_actor_never_opens_memory(oauth_env, sqlite_db):
    async with _client() as c:
        tokens = await _connect(c, RESOURCE)
        tools = await _tools(c, "/mcp", tokens["access_token"])
        assert "room_inbox" in tools and "sql_query" not in tools
        assert await _tools(c, "/mcp/memory", tokens["access_token"]) == 401
        assert await _tools(c, "/mcp/memory", "r" * 40) == 401
        assert "sql_query" in await _tools(c, "/mcp/memory", "m" * 40)


@pytest.mark.asyncio
async def test_memory_is_granted_only_to_listed_actors(oauth_env, sqlite_db):
    async with _client() as c:
        assert (await _connect(c, MEMORY_RESOURCE, actor="dot")).get("denied")


@pytest.mark.asyncio
async def test_expired_access_token_is_rejected(oauth_env, sqlite_db):
    async with _client() as c:
        tokens = await _connect(c, MEMORY_RESOURCE)
        async with get_session() as s:
            await s.execute(update(RoomOAuthGrant)
                            .where(RoomOAuthGrant.token_hash == grant_hash(tokens["access_token"]))
                            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        assert await _tools(c, "/mcp/memory", tokens["access_token"]) == 401


@pytest.mark.asyncio
async def test_foreign_redirect_is_refused_at_authorize(oauth_env, sqlite_db):
    async with _client() as c:
        reg = await c.post("/register", json={
            "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
        _, challenge = _pkce()
        r = await c.get("/authorize", params={
            "response_type": "code", "client_id": reg.json()["client_id"],
            "redirect_uri": "https://claude.ai/evil", "code_challenge": challenge,
            "code_challenge_method": "S256", "resource": MEMORY_RESOURCE},
            follow_redirects=False)
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_public_clients_only_for_public_callback_hosts(oauth_env, sqlite_db, monkeypatch):
    def info(host: str) -> OAuthClientInformationFull:
        return OAuthClientInformationFull(
            client_id=f"public-{host}", token_endpoint_auth_method="none",
            redirect_uris=[AnyUrl(f"https://{host}/oauth/callback")])

    provider = RoomOAuthProvider()
    await provider.register_client(info("chatgpt.com"))
    assert await provider.get_client("public-chatgpt.com") is not None
    with pytest.raises(RegistrationError):
        await provider.register_client(info("elsewhere.example"))
    monkeypatch.setenv("OAUTH_PUBLIC_CLIENT_HOSTS", "claude.ai")
    with pytest.raises(RegistrationError):
        await provider.register_client(info("chatgpt.com"))


def test_realm_comes_from_resource_and_keeps_only_its_scopes():
    assert requested_realm(MEMORY_RESOURCE, None) == ("memory", ["memory:read", "memory:write"])
    assert requested_realm(MEMORY_RESOURCE, ["room:read", "memory:read"]) == (
        "memory", ["memory:read"])
    assert requested_realm(None, None)[0] == "room"
    assert requested_realm(None, ["memory:read", "memory:write"])[0] == "memory"
    with pytest.raises(AuthorizeError):
        requested_realm("https://elsewhere.example/mcp", None)
    with pytest.raises(AuthorizeError):
        requested_realm(MEMORY_RESOURCE, ["room:read"])
    with pytest.raises(AuthorizeError):
        requested_realm(None, ["room:read", "memory:read"])
