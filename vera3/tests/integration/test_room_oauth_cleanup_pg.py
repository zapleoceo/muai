"""PostgreSQL: concurrent sign-ins purge expired room OAuth grants without a deadlock.

25.12 21:25:33 UTC POST /token answered 500 (deadlock detected): two refreshes deleted the
expired rows of room_oauth_grants in different orders inside their own transactions.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import timedelta

import asyncpg
import pytest
import pytest_asyncio
import vera_shared.db.engine as engine_mod
from mcp.server.auth.provider import OAuthClientInformationFull, TokenError
from pydantic import AnyUrl
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_mcp import room_oauth
from vera_mcp.oauth_models import RoomOAuthGrant
from vera_mcp.room_oauth import (
    RESOURCE,
    SCOPES,
    RoomOAuthProvider,
    purge_expired_grants,
)
from vera_mcp.room_oauth_grant import grant_hash

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]

CLIENT = OAuthClientInformationFull(
    client_id="cleanup-client", client_secret="test-secret",
    redirect_uris=[AnyUrl("https://chatgpt.com/oauth/callback")])
DATA = json.dumps({"scopes": SCOPES, "resource": RESOURCE})
INSERT = ("INSERT INTO room_oauth_grants (token_hash, kind, client_id, actor, data_json,"
          " expires_at, family_id) VALUES ($1, $2, $3, 'dot', $4, now() + $5::interval, $6)")


@pytest_asyncio.fixture
async def db(monkeypatch):
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("ROOM_OAUTH_ACTORS", "dot")
    schema = "oauth_cleanup_" + uuid.uuid4().hex
    admin = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, pool_size=10, connect_args={"server_settings": {
        "search_path": schema, "lock_timeout": "10s"}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(RoomOAuthGrant.__table__.create)
        monkeypatch.setattr(engine_mod, "AsyncSessionLocal",
                            async_sessionmaker(engine, expire_on_commit=False))
        yield admin
    finally:
        await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


async def _expired(admin, count: int, prefix: str = "old") -> None:
    for n in range(count):
        await admin.execute(INSERT, grant_hash(f"{prefix}-{n}"), "access", CLIENT.client_id,
                            DATA, timedelta(hours=-1), f"{prefix}-{n}")


async def _refresh(admin, token: str) -> None:
    await admin.execute(INSERT, grant_hash(token), "refresh", CLIENT.client_id, DATA,
                        timedelta(hours=1), f"fam-{token}")


async def _expired_left(admin) -> int:
    return await admin.fetchval("SELECT count(*) FROM room_oauth_grants WHERE expires_at < now()")


async def test_two_concurrent_refreshes_with_hundred_expired_both_succeed(db):
    provider = RoomOAuthProvider()
    for round_ in range(5):
        await _expired(db, 100, prefix=f"r{round_}")
        await _refresh(db, f"a{round_}")
        await _refresh(db, f"b{round_}")
        tokens = [await provider.load_refresh_token(CLIENT, f"{side}{round_}") for side in "ab"]
        issued = await asyncio.wait_for(asyncio.gather(*(
            provider.exchange_refresh_token(CLIENT, t, SCOPES) for t in tokens)), 30)
        assert all(t.access_token and t.refresh_token for t in issued)
        assert await _expired_left(db) == 0
        for t in issued:
            assert (await provider.load_access_token(t.access_token)).subject == "dot"


async def test_concurrent_replay_of_one_refresh_key_issues_once(db):
    await _expired(db, 100)
    await _refresh(db, "same")
    provider = RoomOAuthProvider()
    token = await provider.load_refresh_token(CLIENT, "same")
    results = await asyncio.wait_for(asyncio.gather(
        provider.exchange_refresh_token(CLIENT, token, SCOPES),
        provider.exchange_refresh_token(CLIENT, token, SCOPES), return_exceptions=True), 30)
    assert sum(isinstance(r, TokenError) for r in results) == 1
    assert await _expired_left(db) == 0


async def test_purge_skips_rows_locked_elsewhere(db):
    await _expired(db, 100)
    holder = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    schema = await db.fetchval("SELECT current_schema()")
    try:
        await holder.execute(f"SET search_path TO {schema}")
        async with holder.transaction():
            await holder.execute("SELECT 1 FROM room_oauth_grants ORDER BY token_hash"
                                 " LIMIT 10 FOR UPDATE")
            # Does not wait for the held rows: deletes the other 90 at once.
            assert await asyncio.wait_for(purge_expired_grants(), 5) == 90
        assert await _expired_left(db) == 10
        assert await purge_expired_grants() == 10
    finally:
        await holder.close()


async def test_purge_takes_at_most_one_batch(db):
    await _expired(db, room_oauth.PURGE_BATCH + 20)
    assert await purge_expired_grants() == room_oauth.PURGE_BATCH
    assert await _expired_left(db) == 20


async def test_cleanup_failure_does_not_fail_sign_in(db, monkeypatch):
    await _expired(db, 3)
    await _refresh(db, "ok")

    def broken(*_args, **_kwargs):
        raise RuntimeError("cleanup down")

    monkeypatch.setattr(room_oauth, "select", broken)
    provider = RoomOAuthProvider()
    issued = await provider.exchange_refresh_token(
        CLIENT, await provider.load_refresh_token(CLIENT, "ok"), SCOPES)
    assert issued.access_token
    assert await _expired_left(db) == 3
