"""Доступ к OA без живых учётных записей. Сетевой вызов заменён на фикстуру."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from console_kit import BASE, client, console_app
from dashboard.console import secrets_repo
from dashboard.console import zalo_service as oa
from sqlalchemy.exc import SQLAlchemyError
from vera_shared import crypto

pytestmark = pytest.mark.asyncio
PATH = "/console/api/connectors/zalo/"
FAKE = "fixture-" + "x" * 32
PAYLOAD = {"token": FAKE, "version": 0}
REVOKE = {"confirmed": True, "version": 1}


@pytest.fixture
def provider(monkeypatch):
    calls, replies = [], []

    async def stub(self, request, **kwargs):
        assert request.method == "GET" and str(request.url) == "https://openapi.zalo.me/v2.0/oa/getoa"
        assert not self.follow_redirects and request.headers["access_token"] == FAKE
        calls.append(request.method)
        reply = replies.pop(0) if replies else {"error": 0, "data": {"oaid": "987", "name": "hidden"}}
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    original = httpx.AsyncClient.send

    async def dispatch(self, request, **kwargs):
        if request.url.host == "testserver":
            return await original(self, request, **kwargs)
        return await stub(self, request, **kwargs)

    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    monkeypatch.setattr(httpx.AsyncClient, "send", dispatch)
    return calls, replies


async def test_owner_origin_and_validation(sqlite_db, provider):
    app = console_app()
    async with client(app, signed_in=False) as c:
        for action in ("connect", "check", "revoke"):
            assert (await c.post(PATH + action, json=PAYLOAD)).status_code == 401
    async with client(app) as c:
        for action in ("connect", "check", "revoke"):
            r = await c.post(PATH + action, json=PAYLOAD, headers={"origin": "https://invalid.test"})
            assert r.status_code == 403
        assert (await c.post(PATH + "other")).status_code == 404
        for raw in (FAKE, "[]"):
            r = await c.post(PATH + "connect", content=raw)
            assert r.status_code == 400 and FAKE not in r.text
        for bad in ({"key": FAKE}, FAKE + "\nheader", None):
            r = await c.post(PATH + "connect", json={"token": bad, "version": 0})
            assert r.json() == {"result": "format"} and FAKE not in r.text
    assert not provider[0]


async def test_connect_check_revoke(sqlite_db, provider, caplog):
    calls, replies = provider
    async with client(console_app()) as c:
        assert (await c.post(PATH + "connect", json=PAYLOAD)).json() == {"result": "verified"}
        saved, _ = await secrets_repo.read("zalo_oa")
        assert crypto.is_encrypted(saved) and FAKE not in saved
        summary = (await c.get("/console/api/connectors")).text
        assert FAKE not in summary and "hidden" not in summary and "oaid" not in summary
        assert len(calls) == 1
        replies.append(httpx.ReadTimeout(FAKE))
        assert (await c.post(PATH + "check", json={"version": 1})).json()["result"] == "timeout"
        row = await oa.zalo_summary()
        assert row["state"] == "error" and row["stored"] and row["issue"] == "timeout"
        assert (await c.post(PATH + "check", json={"version": 2})).json()["result"] == "verified"
        assert (await oa.zalo_summary())["state"] == "connected"
        assert (await c.post(PATH + "revoke", json=REVOKE)).json()["result"] == "conflict"
        assert (await c.post(PATH + "revoke", json={"version": 3})).json()["result"] == "confirm"
        assert (await c.post(PATH + "revoke", json={**REVOKE, "version": 3})).json()["result"] == "revoked"
        assert await secrets_repo.read("zalo_oa") is None
        assert (await oa.zalo_summary())["state"] == "inactive"
        assert await oa.change_oa("check", {"version": 4}) == "renew"
    assert len(calls) == 3 and FAKE not in caplog.text


async def test_lifetime_is_not_renewed_by_check(sqlite_db, provider, monkeypatch):
    now = oa.utc_naive_now()
    monkeypatch.setattr(oa, "utc_naive_now", lambda: now)
    assert await oa.change_oa("connect", PAYLOAD) == "verified"
    now += timedelta(hours=24)
    assert (await oa.zalo_summary())["state"] == "stale"
    assert await oa.change_oa("check", {"version": 1}) == "verified"
    now += timedelta(hours=1)
    assert (await oa.zalo_summary())["state"] == "expired"
    assert await oa.change_oa("check", {"version": 2}) == "renew"
    assert await oa.change_oa("connect", {**PAYLOAD, "version": 2}) == "renew"
    assert len(provider[0]) == 2


async def test_provider_refusal_does_not_replace_existing_access(sqlite_db, provider):
    assert await oa.change_oa("connect", PAYLOAD) == "verified"
    provider[1].extend([{"error": -124, "message": FAKE}, httpx.Response(403)])
    assert await oa.change_oa("connect", {**PAYLOAD, "version": 1}) == "denied"
    assert (await oa.zalo_summary())["state"] == "connected"
    assert await oa.change_oa("check", {"version": 1}) == "denied"
    summary = await oa.zalo_summary()
    assert summary["issue"] == "denied" and not summary["stored"] and summary["state"] == "expired"
    marker, _ = await secrets_repo.read("zalo_oa")
    assert FAKE not in crypto.decrypt(marker)
    assert await oa.change_oa("connect", {**PAYLOAD, "version": 2}) == "verified"


async def test_revoke_beats_pending_verification(sqlite_db, provider, monkeypatch):
    assert await oa.change_oa("connect", PAYLOAD) == "verified"

    async def revoke_while_checking(token):
        assert await oa.change_oa("revoke", REVOKE) == "revoked"
        return "verified"

    monkeypatch.setattr(oa, "_probe", revoke_while_checking)
    assert await oa.change_oa("check", {"version": 1}) == "conflict"
    assert await secrets_repo.read("zalo_oa") is None


async def test_transient_and_malformed_never_saved(sqlite_db, provider):
    for reply in [httpx.Response(302), httpx.Response(503), httpx.Response(200, text=FAKE),
                  httpx.ConnectError(FAKE), [], {"error": False}, {"error": 0, "data": {}}]:
        provider[1].append(reply)
        assert await oa.change_oa("connect", PAYLOAD) == "unavailable"
    provider[1].append({"error": -999, "message": FAKE})
    assert await oa.change_oa("connect", PAYLOAD) == "rejected"
    assert (await oa.zalo_summary())["state"] == "new"


async def test_unavailable_key_and_storage(sqlite_db, provider, monkeypatch):
    assert await oa.change_oa("connect", PAYLOAD) == "verified"
    monkeypatch.setattr(crypto, "token_secret", lambda: "")
    monkeypatch.delenv("TOKEN_STORAGE_KEY", raising=False)
    assert await oa.change_oa("connect", {**PAYLOAD, "version": 1}) == "setup"
    summary = await oa.zalo_summary()
    assert summary["state"] == "unknown" and not summary["ready"] and summary["stored"]
    assert await oa.change_oa("revoke", REVOKE) == "revoked"

    async def unavailable(name):
        raise SQLAlchemyError(FAKE)

    monkeypatch.setattr(secrets_repo, "secret_snapshot", unavailable)
    row = await oa.zalo_summary()
    assert row["state"] == "unknown" and FAKE not in str(row)
