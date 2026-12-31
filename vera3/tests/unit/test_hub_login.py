"""Кнопка «Войти через браузер»: вход, чужой и повторный state, issuer, отказ, без секретов."""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console import session
from dashboard.console.vera import hub_login
from dashboard.console.vera.gate import PREFIX
from hub_oauth_support import SCOPES, URL, FakeOAuth
from hub_support import HUB_KEY
from vera_shared.hub import upstream_oauth as oauth
from vera_shared.hub.repo_oauth import open_grant
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.spec import UpstreamSpec

pytestmark = pytest.mark.asyncio
START, BACK = f"{PREFIX}/hub/oauth/start", f"{PREFIX}/hub/oauth/callback"
SPEC = {"project": "vera", "slug": "cloudflare", "url": URL, "auth_kind": "oauth"}


@pytest_asyncio.fixture
async def fake(monkeypatch, sqlite_db, caplog) -> FakeOAuth:
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://my.example")
    server = FakeOAuth()
    monkeypatch.setattr(hub_login, "_client", server.client)
    await save_upstream(UpstreamSpec(**SPEC))
    return server


async def _begin(owner: httpx.AsyncClient) -> str:
    reply = await owner.post(START, json={"id": 1})
    assert reply.status_code == 200, reply.text
    return reply.json()["url"]


async def _secret() -> str | None:
    return (await list_upstreams())[0].secret_enc


async def test_login_stores_a_sealed_grant_and_registers_once(fake, caplog):
    async with client(console_app()) as owner:
        url = await _begin(owner)
        asked = httpx.URL(url).params
        assert asked["redirect_uri"] == "https://my.example/api/vera/hub/oauth/callback"
        assert asked["scope"].split() == SCOPES
        done = await owner.get(BACK, params=fake.approve(url))
        assert done.status_code == 200 and "Вход выполнен" in done.text and "не все права" not in done.text
        assert done.headers["cache-control"] == "no-store"
        sealed = await _secret()
        grant = open_grant(sealed)
        assert sealed.startswith("enc1:") and grant["refresh"] == fake.refresh
        listing = await owner.get(f"{PREFIX}/hub/admin")
        assert listing.json()["upstreams"][0]["login"] is True
        # повторный вход: та же регистрация, частичное согласие видно владельцу
        fake.granted = "offline_access user:read"
        again = await owner.get(BACK, params=fake.approve(await _begin(owner)))
        assert f"2 из {len(SCOPES)}" in again.text and len(fake.registered) == 1
        assert fake.registered[0]["redirect_uris"] == [asked["redirect_uri"]]
        seen = done.text + again.text + listing.text + caplog.text
    # код из адреса возврата виден только журналу тестового клиента, токены и ключ клиента нигде
    assert not any(secret in seen for secret in fake.secrets) and "enc1:" not in seen


async def test_state_is_one_time_short_lived_and_bound_to_the_session(fake, monkeypatch):
    async with client(console_app()) as owner, client(console_app()) as other:
        back = fake.approve(await _begin(owner))
        for bad in ({}, {**back, "state": "1." + "x" * 43}, {**back, "state": "2" + back["state"][1:]}):
            assert (await owner.get(BACK, params=bad)).status_code == 403
        assert (await other.get(BACK, params=back)).status_code == 403  # другой вход владельца
        assert fake.token_calls == []
        assert (await owner.get(BACK, params=back)).status_code == 200
        kept = await _secret()
        replay = await owner.get(BACK, params=back)
        assert replay.status_code == 403 and len(fake.token_calls) == 1 and await _secret() == kept

        first = fake.approve(await _begin(owner))
        second = fake.approve(await _begin(owner))  # вторая вкладка гасит первую
        assert (await owner.get(BACK, params=first)).status_code == 403
        monkeypatch.setattr(hub_login, "LOGIN_TTL_S", -1)
        assert (await owner.get(BACK, params=second)).status_code == 403
        owner.cookies.delete(session.CONSOLE_COOKIE)
        assert (await owner.get(BACK, params=second)).status_code == 401


async def test_wrong_issuer_refusal_and_failed_exchange_change_nothing(fake):
    async with client(console_app()) as owner:
        for change, status, text in (
                ({"iss": "https://evil.example"}, 403, "не от того"),
                ({"iss": None}, 403, "не от того"),
                ({"code": None, "error": "access_denied"}, 400, "Вы не дали доступ"),
                ({"code": None, "error": "<b>boom</b>"}, 400, "не дал доступ"),
                ({"code": "unknown"}, 502, "не подтвердил")):
            back = {k: v for k, v in (fake.approve(await _begin(owner)) | change).items() if v is not None}
            reply = await owner.get(BACK, params=back)
            assert reply.status_code == status and text in reply.text and "boom" not in reply.text
            assert (await owner.get(BACK, params=back)).status_code == 403
        assert await _secret() is None and len(fake.registered) == 1
        fake.token_error = httpx.Response(401, json={"error": "invalid_client"})
        await owner.get(BACK, params=fake.approve(await _begin(owner)))
        await _begin(owner)
        assert len(fake.registered) == 2  # пропавшая регистрация заводится заново


async def test_start_errors_are_clear(fake):
    async with client(console_app()) as owner:
        assert (await owner.post(START, json={"id": 9})).status_code == 404
        fake.meta = fake.meta | {"registration_endpoint": None}
        reply = await owner.post(START, json={"id": 1})
        assert reply.status_code == 422 and "не поддерживает" in reply.json()["detail"]
        await save_upstream(UpstreamSpec(**(SPEC | {"auth_kind": "none"})), 1)
        assert (await owner.post(START, json={"id": 1})).status_code == 404


async def test_meta_registration_refusal_explains_required_setup(fake, monkeypatch, caplog):
    await save_upstream(UpstreamSpec(**(SPEC | {"url": oauth.META_ADS_URL})), 1)
    server = oauth.AuthServer(oauth.META_ADS_ISSUER, "https://www.facebook.com/authorize",
                              "https://graph.facebook.com/token", "https://mcp.facebook.com/register", "none")

    async def discover(http, url):
        assert url == oauth.META_ADS_URL
        return server

    def respond(request):
        return httpx.Response(400, json={"error": "invalid_client_metadata",
                                        "error_description": "PRIVATE-SECRET-LEAK"})

    monkeypatch.setattr(oauth, "discover", discover)
    monkeypatch.setattr(hub_login, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    async with client(console_app()) as owner:
        reply = await owner.post(START, json={"id": 1})
    assert reply.status_code == 422
    assert "Нужен настроенный OAuth-клиент Meta" in reply.json()["detail"]
    assert "url" not in reply.json()
    assert "registration_required stage=registration status=400" in caplog.text
    assert "PRIVATE-SECRET-LEAK" not in reply.text + caplog.text
    assert await _secret() is None
    assert len(await list_upstreams()) == 1


async def test_forget_fences_pending_and_already_exchanged_meta_callbacks(fake, monkeypatch):
    exchanged, finish = asyncio.Event(), asyncio.Event()
    await save_upstream(UpstreamSpec(**(SPEC | {"url": oauth.META_ADS_URL})), 1)
    server = oauth.AuthServer(oauth.META_ADS_ISSUER, "https://www.facebook.com/v27.0/dialog/oauth",
                              "https://graph.facebook.com/v27.0/oauth/access_token", "", "none",
                              oauth.META_ADS_READ_SCOPES, oauth.META_ADS_URL)
    fake.issuer = server.issuer

    async def discover(http, url, *, meta_public):
        assert url == oauth.META_ADS_URL and meta_public
        return server

    async def exchange(http, auth_server, registered, code, verifier):
        assert auth_server.resource == oauth.META_ADS_URL and registered["method"] == "none"
        grant = fake.grant(resource=auth_server.resource, scope=" ".join(auth_server.scopes), client=registered)
        if code == "delayed":
            exchanged.set()
            await finish.wait()
        return grant

    monkeypatch.setattr(oauth, "discover", discover)
    monkeypatch.setattr(oauth, "exchange_code", exchange)

    async with client(console_app()) as owner:
        started = await owner.post(START, json={"id": 1, "meta_app_id": "12345"})
        assert started.status_code == 200
        assert (await owner.get(BACK, params=fake.approve(started.json()["url"]))).status_code == 200
        pending = fake.approve(await _begin(owner))
        assert await _secret() is not None
        assert (await owner.post(f"{PREFIX}/hub/upstream/forget", json={"id": 1})).status_code == 200
        assert (await owner.get(BACK, params=pending)).status_code == 403

        # Forget retains the public App ID. A fresh attempt still must not survive a second revoke.
        back = fake.approve(await _begin(owner)) | {"code": "delayed"}
        delayed = asyncio.create_task(owner.get(BACK, params=back))
        try:
            await asyncio.wait_for(exchanged.wait(), timeout=5)
            assert (await owner.post(f"{PREFIX}/hub/upstream/forget", json={"id": 1})).status_code == 200
        finally:
            finish.set()
            old = await delayed
        assert old.status_code == 409 and await _secret() is None


async def test_meta_app_id_reconnect_skips_registration_and_fences_previous_callback(fake, monkeypatch):
    first_exchange, finish_first = asyncio.Event(), asyncio.Event()
    resource = {"resource": oauth.META_ADS_URL, "authorization_servers": [oauth.META_ADS_ISSUER]}
    meta = {"issuer": oauth.META_ADS_ISSUER, "authorization_endpoint": "https://www.facebook.com/v27.0/dialog/oauth",
            "token_endpoint": "https://graph.facebook.com/v27.0/oauth/access_token",
            "grant_types_supported": ["authorization_code"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post", "none"],
            "scopes_supported": [*oauth.META_ADS_READ_SCOPES, "ads_management"],
            "code_challenge_methods_supported": ["S256"]}
    fake.issuer = oauth.META_ADS_ISSUER
    fake.granted = " ".join(oauth.META_ADS_READ_SCOPES)

    async def respond(request):
        if request.url.path == "/.well-known/oauth-protected-resource/ads":
            return httpx.Response(200, json=resource)
        if request.url.path == "/.well-known/oauth-authorization-server/ads":
            return httpx.Response(200, json=meta)
        assert str(request.url) == meta["token_endpoint"] and request.method == "POST"
        assert "authorization" not in request.headers
        form = httpx.QueryParams(request.content.decode())
        assert "client_secret" not in form and form["grant_type"] == "authorization_code"
        asked = fake.codes[form["code"]]
        assert form["client_id"] == asked["client_id"] and form["resource"] == oauth.META_ADS_URL
        assert oauth.pkce_challenge(form["code_verifier"]) == asked["code_challenge"]
        assert form["redirect_uri"] == asked["redirect_uri"]
        if asked["client_id"] == "12345":
            first_exchange.set()
            await finish_first.wait()
        token = fake.issue()
        token.pop("refresh_token")
        if asked["client_id"] == "67890" and fake.granted == asked["scope"]:
            token.pop("scope")
        return httpx.Response(200, json=token)

    monkeypatch.setattr(hub_login, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    async with client(console_app()) as owner:
        assert (await owner.post(START, json={"id": 1, "meta_app_id": "12345"})).status_code == 422
        await save_upstream(UpstreamSpec(**(SPEC | {"url": oauth.META_ADS_URL})), 1)
        assert (await owner.post(START, json={"id": 1})).status_code == 422  # no app ID and no DCR
        first = await owner.post(START, json={"id": 1, "meta_app_id": "12345"})
        asked = httpx.URL(first.json()["url"]).params
        assert asked["client_id"] == "12345" and asked["scope"].split() == list(oauth.META_ADS_READ_SCOPES)
        assert asked["redirect_uri"] == "https://my.example/api/vera/hub/oauth/callback"

        rerun = await _begin(owner)
        assert httpx.URL(rerun).params["client_id"] == "12345"
        stalled = asyncio.create_task(owner.get(BACK, params=fake.approve(rerun)))
        try:
            await asyncio.wait_for(first_exchange.wait(), timeout=5)
            changed = await owner.post(START, json={"id": 1, "meta_app_id": "67890"})
            assert httpx.URL(changed.json()["url"]).params["client_id"] == "67890"
            done = await owner.get(BACK, params=fake.approve(changed.json()["url"]))
            assert done.status_code == 200 and "вход придётся повторять" in done.text
            saved = await _secret()
            grant = open_grant(saved)
            assert grant["client"]["id"] == "67890"
            assert grant["scope"].split() == list(oauth.META_ADS_READ_SCOPES)
        finally:
            finish_first.set()
            old = await stalled
        assert old.status_code == 409 and await _secret() == saved
        assert httpx.URL(await _begin(owner)).params["client_id"] == "67890"

        fake.granted += " ads_management"
        too_broad = await owner.get(BACK, params=fake.approve(await _begin(owner)))
        assert too_broad.status_code == 422 and await _secret() == saved

        meta["token_endpoint_auth_methods_supported"] = ["client_secret_basic"]
        denied = await owner.post(START, json={"id": 1, "meta_app_id": "12345"})
        assert denied.status_code == 422 and "url" not in denied.json()

        meta["token_endpoint_auth_methods_supported"] = ["none"]
        meta["token_endpoint"] = "https://meta-lookalike.example/oauth/access_token"
        denied = await owner.post(START, json={"id": 1, "meta_app_id": "12345"})
        assert denied.status_code == 422 and "url" not in denied.json()
        assert await _secret() == saved
