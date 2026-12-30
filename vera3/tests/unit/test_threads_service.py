"""Credential fencing, rotation and the read-only acceptance probe."""
from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import select
from threads_kit import ThreadsServer
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.threads import repo, service
from vera_shared.threads.api import ThreadsAPI, ThreadsError

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def account(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", "test-key-" * 8)
    await repo.swap(repo.APP, 0, {"secret": "app-secret-value"})
    return ThreadsServer()


async def _start() -> str:
    return parse_qs(urlsplit(await service.start("browser")).query)["state"][0]


async def _grant(days: int = 60) -> dict:
    return {"access_token": "long-token", "user_id": "42", "issued_at": time.time() - 2 * 86400,
            "expires_at": time.time() + days * 86400}


async def test_connect_encrypted_and_replay_refused(account, sqlite_db):
    state = await _start()
    async with account.client() as http:
        api = ThreadsAPI(http)
        await service.complete(state, "browser", "code", api)
        with pytest.raises(ThreadsError, match="использован"):
            await service.complete(state, "browser", "code", api)
    _, grant = await repo.snapshot(repo.GRANT)
    assert grant["expires_at"] - grant["issued_at"] == 5184000
    async with sqlite_db() as db:
        stored = list((await db.scalars(select(ConsoleSecretRow.value_enc))).all())
    assert "long-token" not in str(stored) and "app-secret-value" not in str(stored)
    ups = await list_upstreams()
    assert [(u.project, u.slug, u.cache_ttl_s) for u in ups] == [("vera", "threads", 0)]


async def test_browser_mismatch_does_not_consume_state(account):
    state = await _start()
    async with account.client() as http:
        api = ThreadsAPI(http)
        with pytest.raises(ThreadsError):
            await service.complete(state, "other-browser", "code", api)
        assert not account.calls
        await service.complete(state, "browser", "code", api)


async def test_changed_app_secret_refuses_pending_login(account):
    state = await _start()
    await repo.swap(repo.APP, 1, {"secret": "different"})
    async with account.client() as http:
        with pytest.raises(ThreadsError, match="Ключ изменён"):
            await service.complete(state, "browser", "code", ThreadsAPI(http))
    assert not account.calls


async def test_revocation_during_exchange_does_not_restore_token(account):
    state = await _start()

    async def revoke():
        await service.revoke("42")

    account.on_exchange = revoke
    async with account.client() as http:
        with pytest.raises(ThreadsError, match="отменено"):
            await service.complete(state, "browser", "code", ThreadsAPI(http))
    assert (await repo.snapshot(repo.GRANT))[1] is None


async def test_refresh_only_near_expiry_and_not_expired(account):
    await repo.swap(repo.GRANT, 0, await _grant())
    async with account.client() as http:
        api = ThreadsAPI(http)
        assert not await service.refresh(api)
        await repo.swap(repo.GRANT, 1, await _grant(5))
        assert await service.refresh(api)
        _, grant = await repo.snapshot(repo.GRANT)
        assert grant["access_token"] == "renewed-token"
        await repo.swap(repo.GRANT, 3, await _grant(-1))
        with pytest.raises(ThreadsError, match="expired"):
            await service.refresh(api)
    assert len(account.calls) == 1


async def test_revocation_during_refresh_does_not_restore_token(account):
    await repo.swap(repo.GRANT, 0, await _grant(1))

    async def revoke():
        await service.revoke("42")

    account.on_refresh = revoke
    async with account.client() as http:
        assert not await service.refresh(ThreadsAPI(http))
    assert (await repo.snapshot(repo.GRANT))[1] is None


async def test_other_user_revoke_preserves_account_and_repeated_revoke_is_safe(account):
    await repo.swap(repo.GRANT, 0, await _grant())
    await service.revoke("99")
    assert (await repo.snapshot(repo.GRANT))[1]
    await service.revoke("42")
    await service.revoke("42")
    assert (await repo.snapshot(repo.GRANT))[1] is None


async def test_probe_reads_profile_three_posts_and_each_insight_without_publishing(account):
    await repo.swap(repo.GRANT, 0, await _grant())
    async with account.client() as http:
        result = await service.probe(ThreadsAPI(http))
    assert result["profile"]["id"] == "42"
    assert [p["id"] for p in result["posts"]] == ["3", "2", "1"]
    assert all(p["insights"]["data"][0]["values"][0]["value"] == 10 for p in result["posts"])
    assert len(account.calls) == 5
    assert all(c[0] == "GET" for c in account.calls)
    assert "long-token" not in str(result)


async def test_no_token_or_expired_token_requires_login(account):
    async with account.client() as http:
        api = ThreadsAPI(http)
        with pytest.raises(ThreadsError, match="Подключите"):
            await service.call("profile", {}, api)
        await repo.swap(repo.GRANT, 0, await _grant(-1))
        with pytest.raises(ThreadsError, match="Подключите"):
            await service.call("publish", {"text": "A post"}, api)
    assert not account.calls
