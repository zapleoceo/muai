"""Expired room OAuth grants are purged after the token is issued, never inside it."""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from mcp.server.auth.provider import (
    AuthorizationCode,
    OAuthClientInformationFull,
    TokenError,
)
from pydantic import AnyUrl
from sqlalchemy import func, select
from vera_mcp import room_oauth
from vera_mcp.oauth_models import RoomOAuthGrant
from vera_mcp.room_oauth import (
    RESOURCE,
    SCOPES,
    RoomOAuthProvider,
    purge_expired_grants,
)
from vera_mcp.room_oauth_grant import expiry_after, grant_hash
from vera_mcp.server import build_app
from vera_shared.db.engine import get_session

CLIENT = OAuthClientInformationFull(
    client_id="cleanup-client", client_secret="test-secret",
    redirect_uris=[AnyUrl("https://chatgpt.com/oauth/callback")])


def _grant(token: str, *, expires_at: datetime, kind: str = "refresh",
           family: str = "fam") -> RoomOAuthGrant:
    return RoomOAuthGrant(token_hash=grant_hash(token), kind=kind, client_id=CLIENT.client_id,
                          actor="dot", family_id=family, expires_at=expires_at,
                          data_json=json.dumps({"scopes": SCOPES, "resource": RESOURCE}))


async def _seed(expired: int, live: dict[str, str]) -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    async with get_session() as db:
        for n in range(expired):
            db.add(_grant(f"old-{n}", expires_at=past, kind="access", family=f"old-{n}"))
        for token, family in live.items():
            db.add(_grant(token, expires_at=expiry_after(3600), family=family))


async def _count(*, expired: bool) -> int:
    now = datetime.now(UTC)
    cond = RoomOAuthGrant.expires_at < now if expired else RoomOAuthGrant.expires_at >= now
    async with get_session() as db:
        return await db.scalar(select(func.count()).select_from(RoomOAuthGrant).where(cond))


@pytest.fixture
def actors(monkeypatch):
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("ROOM_OAUTH_ACTORS", "dot")


@pytest.mark.asyncio
async def test_purge_deletes_only_expired_in_batches(sqlite_db):
    await _seed(7, {"live-1": "fam-1"})
    assert await purge_expired_grants(limit=5) == 5
    assert await _count(expired=True) == 2
    assert await purge_expired_grants() == 2
    assert await purge_expired_grants() == 0
    assert await _count(expired=False) == 1


@pytest.mark.asyncio
async def test_refresh_purges_after_issue_and_keeps_rotation(sqlite_db, actors):
    await _seed(100, {"rt-1": "fam-1"})
    provider = RoomOAuthProvider()
    refresh = await provider.load_refresh_token(CLIENT, "rt-1")
    rotated = await provider.exchange_refresh_token(CLIENT, refresh, SCOPES)
    assert await _count(expired=True) == 0
    assert (await provider.load_access_token(rotated.access_token)).subject == "dot"
    # A replayed refresh key is still refused, and revocation still drops the new family.
    with pytest.raises(TokenError):
        await provider.exchange_refresh_token(CLIENT, refresh, SCOPES)
    await provider.revoke_token(await provider.load_refresh_token(CLIENT, rotated.refresh_token))
    assert await provider.load_access_token(rotated.access_token) is None


@pytest.mark.asyncio
async def test_cleanup_failure_does_not_fail_sign_in(sqlite_db, actors, monkeypatch, caplog):
    await _seed(3, {"rt-2": "fam-2"})

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom rt-2")

    monkeypatch.setattr(room_oauth, "select", broken)
    provider = RoomOAuthProvider()
    refresh = await provider.load_refresh_token(CLIENT, "rt-2")
    with caplog.at_level(logging.WARNING, logger="vera_mcp.room_oauth"):
        rotated = await provider.exchange_refresh_token(CLIENT, refresh, SCOPES)
    assert rotated.access_token and rotated.refresh_token
    assert await _count(expired=True) == 3
    assert "cleanup failed: RuntimeError" in caplog.text
    for secret in ("rt-2", rotated.access_token, rotated.refresh_token):
        assert secret not in caplog.text


@asynccontextmanager
async def _http():
    app = build_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c


@pytest.mark.asyncio
async def test_token_route_answers_400_when_refresh_key_is_used_concurrently(
        sqlite_db, actors, monkeypatch):
    """Two /token calls with one refresh key: the loser gets 400 invalid_grant, not 500.

    Both requests load the key before either rotates it (the race on prod), so the
    second reaches exchange_refresh_token with a row that is already gone.
    """
    monkeypatch.setenv("ROOM_OAUTH_KEY", "unit-test-room-key-not-production-0123456789")
    monkeypatch.setenv("INTERNAL_SECRET", "test-internal-secret")
    provider = RoomOAuthProvider()
    await provider.register_client(
        CLIENT.model_copy(update={"token_endpoint_auth_method": "client_secret_post"}))
    await _seed(5, {"rt-3": "fam-3"})
    stale = await provider.load_refresh_token(CLIENT, "rt-3")
    real_load = RoomOAuthProvider.load_refresh_token

    async def racing_load(self, client, token):
        return stale if token == "rt-3" else await real_load(self, client, token)

    monkeypatch.setattr(RoomOAuthProvider, "load_refresh_token", racing_load)
    form = {"grant_type": "refresh_token", "refresh_token": "rt-3", "resource": RESOURCE,
            "client_id": CLIENT.client_id, "client_secret": CLIENT.client_secret}
    async with _http() as c:
        first = await c.post("/token", data=form)
        replay = await c.post("/token", data=form)
    assert first.status_code == 200, first.text
    assert replay.status_code == 400, replay.text
    assert replay.json()["error"] == "invalid_grant"
    assert (await provider.load_access_token(first.json()["access_token"])).subject == "dot"


@pytest.mark.asyncio
async def test_refused_exchanges_raise_token_error_and_keep_grants(sqlite_db, actors):
    await _seed(0, {"rt-4": "fam-4"})
    provider = RoomOAuthProvider()
    refresh = await provider.load_refresh_token(CLIENT, "rt-4")
    with pytest.raises(TokenError) as widened:
        await provider.exchange_refresh_token(CLIENT, refresh, [*SCOPES, "memory:read"])
    assert widened.value.error == "invalid_scope"
    # A refused exchange consumes nothing: the key still rotates afterwards.
    assert (await provider.exchange_refresh_token(CLIENT, refresh, SCOPES)).access_token

    gone = AuthorizationCode.model_validate({
        "code": "never-issued", "scopes": SCOPES, "expires_at": expiry_after(60).timestamp(),
        "client_id": CLIENT.client_id, "code_challenge": "x" * 43,
        "redirect_uri": "https://chatgpt.com/oauth/callback",
        "redirect_uri_provided_explicitly": True, "resource": RESOURCE, "subject": "dot"})
    with pytest.raises(TokenError) as missing:
        await provider.exchange_authorization_code(CLIENT, gone)
    assert missing.value.error == "invalid_grant"
