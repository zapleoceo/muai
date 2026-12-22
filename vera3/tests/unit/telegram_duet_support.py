"""Synthetic authorization flow over an in-process ASGI transport."""
from __future__ import annotations

import base64
import hashlib
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx
from vera_mcp.server import build_app
from vera_shared import telegram_duet as duet

SECRET = "test-duet-internal-only"
VERIFIER = "test-verifier-" + "a" * 55
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def bearer(token):
    return {**MCP_HEADERS, "Authorization": "Bearer " + token}


def query(url):
    return parse_qs(urlparse(url).query)


async def register(client, callbacks=None):
    response = await client.post("/register", json={
        "redirect_uris": callbacks or [duet.CALLBACK], "client_name": "Claude Duet",
        "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"]})
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


async def authorize(client, client_id, *, resource=duet.RESOURCE, scopes=duet.SCOPES,
                    callback=duet.CALLBACK):
    response = await client.get("/authorize", params={
        "client_id": client_id, "response_type": "code", "redirect_uri": callback,
        "state": "test-state", "code_challenge": CHALLENGE, "code_challenge_method": "S256",
        "resource": resource, "scope": " ".join(scopes)}, follow_redirects=False)
    assert response.status_code in (302, 303), response.text
    return query(response.headers["location"])


async def approve(client, ticket, actor=duet.ACTOR, send=False, direct=False, rules=False):
    return await client.post("/oauth/internal/consent", headers={"X-Internal-Secret": SECRET},
                             json={"ticket": ticket, "actor": actor, "allow_telegram_send": send,
                                   "allow_telegram_direct": direct, "allow_telegram_rules": rules})


async def connect(client, client_id, scopes=duet.SCOPES, send=True, direct=False, rules=False):
    start = await authorize(client, client_id, scopes=scopes)
    response = await approve(client, start["ticket"][0], send=send, direct=direct, rules=rules)
    assert response.status_code == 200, response.text
    code = query(response.json()["redirect_uri"])["code"][0]
    result = await client.post("/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "code_verifier": VERIFIER, "redirect_uri": duet.CALLBACK, "resource": duet.RESOURCE})
    assert result.status_code == 200, result.text
    return result.json()


async def rpc(client, path, token, method="tools/list", **params):
    return await client.post(path, headers=bearer(token),
                             json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


async def revoke(client, client_id, token):
    return await client.post("/revoke", data={"client_id": client_id, "client_secret": "", "token": token})


@asynccontextmanager
async def synthetic_app(monkeypatch):
    for key, value in {"ROOM_OAUTH_ENABLED": "1", "ROOM_OAUTH_ACTORS": "dot,claude-duet",
                       "ROOM_OAUTH_REDIRECT_HOSTS": "claude.ai,chatgpt.com",
                       "MEMORY_OAUTH_ACTORS": "claude-duet", "ROOM_OAUTH_KEY": "x" * 44,
                       "INTERNAL_SECRET": SECRET, "ROOM_TOKENS": "other:" + "r" * 40,
                       "MCP_TOKENS": "other:" + "m" * 40, "MCP_EVENTS_DELIVERY": "0",
                       "OWNER_TELEGRAM_ID": "123456"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TELEGRAM_DUET_CLIENT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_DUET_SETUP", raising=False)
    app = build_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client
