"""Апстрим хаба со входом OAuth: обновление токена, гонка, отзыв, кеш и отсутствие секретов."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
import pytest
from hub_oauth_support import SCOPES, URL, FakeOAuth
from hub_support import HUB_KEY
from vera_hub.catalog import Catalog
from vera_hub.errors import UpstreamError
from vera_hub.health import check_all
from vera_hub.response_cache import read_only
from vera_hub.upstreams import Registry
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.db.models_hub import HubUpstreamRow, upstream_dict
from vera_shared.hub import upstream_oauth as oauth
from vera_shared.hub.names import HubNameError
from vera_shared.hub.repo_oauth import login_secret, open_grant, renew_grant, save_grant
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.hub.status import connector_state, connector_view

pytestmark = pytest.mark.asyncio
SPEC = {"project": "vera", "slug": "cloudflare", "url": URL, "auth_kind": "oauth"}


async def test_meta_ads_oauth_requests_every_known_permission_on_offer():
    resource = "https://mcp.facebook.com/ads"
    issuer = "https://www.facebook.com/ads"
    registration = "https://mcp.facebook.com/.well-known/register/ads"

    def respond(request: httpx.Request) -> httpx.Response:
        match str(request.url):
            case "https://mcp.facebook.com/.well-known/oauth-protected-resource/ads":
                return httpx.Response(200, json={"resource": resource, "authorization_servers": [issuer]})
            case "https://www.facebook.com/.well-known/oauth-authorization-server/ads":
                return httpx.Response(200, json={
                    "issuer": issuer, "authorization_endpoint": "https://www.facebook.com/v27.0/dialog/oauth",
                    "token_endpoint": "https://graph.facebook.com/v27.0/oauth/access_token",
                    "registration_endpoint": registration, "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                    "grant_types_supported": ["authorization_code"],
                    "scopes_supported": ["ads_management", "ads_read", "business_management", "ads_mcp_management",
                                         "unknown_scope"],
                })
            case url if url == registration:
                assert request.method == "POST"
                form = json.loads(request.content)
                assert form["scope"] == "ads_mcp_management ads_read ads_management business_management"
                assert form["grant_types"] == ["authorization_code"]
                assert form["response_types"] == ["code"]
                assert form["token_endpoint_auth_method"] == "none"
                return httpx.Response(201, json={"client_id": "test-public-client"})
            case _:
                pytest.fail(f"Unexpected OAuth request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        server = await oauth.discover(http, resource)
        client = await oauth.register_client(http, server, "https://vera.example/callback")
    params = httpx.URL(oauth.authorize_url(server, client, "state", "verifier")).params
    assert params["scope"] == "ads_mcp_management ads_read ads_management business_management"
    assert params["resource"] == resource
    assert params["code_challenge_method"] == "S256"
    assert client["method"] == "none" and client["secret"] == ""


@pytest.mark.parametrize("metadata", [
    {},
    {"grant_types_supported": None},
    {"grant_types_supported": ["refresh_token", "client_credentials", "authorization_code"]},
])
async def test_registration_retains_refresh_for_other_compatible_metadata(metadata: dict) -> None:
    fake = FakeOAuth()
    fake.meta.update(metadata)
    async with fake.client() as http:
        server = await oauth.discover(http, URL)
        await oauth.register_client(http, server, "https://vera.example/callback")
    assert fake.registered[0]["grant_types"] == ["authorization_code", "refresh_token"]


@pytest.mark.parametrize("grants", [[], ["refresh_token"], ["client_credentials", "implicit"]])
async def test_discovery_rejects_an_explicit_array_without_authorization_code(grants: list[str]) -> None:
    fake = FakeOAuth()
    fake.meta["grant_types_supported"] = grants
    async with fake.client() as http:
        with pytest.raises(oauth.OAuthError, match="unsupported"):
            await oauth.discover(http, URL)
    assert fake.registered == []


@pytest.fixture
def fake(monkeypatch, sqlite_db) -> FakeOAuth:
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    return FakeOAuth()


async def _signed_in(fake: FakeOAuth, **over) -> tuple[Registry, int]:
    uid = await save_upstream(UpstreamSpec(**SPEC))
    assert await save_grant(uid, URL, fake.grant(**over))
    return Registry(http=fake.client()), uid


async def _call(reg: Registry):
    up = await reg.find("vera", "cloudflare")
    return await reg.call(up, "tools/call", {"name": "execute", "arguments": {}})


async def _row() -> HubUpstreamRow:
    return (await list_upstreams())[0]


@pytest.mark.parametrize(("saved_scope", "returned_scope", "allowed"), [
    ("ads_mcp_management ads_read", None, True),
    ("ads_mcp_management ads_read", "ads_read", True),
    ("ads_mcp_management ads_read", "ads_mcp_management ads_read ads_management public_profile", True),
    ("ads_mcp_management ads_read", "ads_mcp_management ads_read unknown_scope", False),
    ("ads_mcp_management ads_read unknown_scope", None, False),
])
async def test_meta_refresh_declines_extra_scopes_without_replacing_the_grant(fake, saved_scope, returned_scope, allowed):
    url = oauth.META_ADS_URL
    uid = await save_upstream(UpstreamSpec(**(SPEC | {"url": url})))
    grant = fake.grant(resource=url, scope=saved_scope, client={"id": "12345", "secret": "", "method": "none"})
    assert await save_grant(uid, url, grant)
    sealed = (await _row()).secret_enc

    def respond(request: httpx.Request) -> httpx.Response:
        params = httpx.QueryParams(request.content.decode())
        assert params["resource"] == url and params["grant_type"] == "refresh_token"
        token = fake.issue()
        if returned_scope is None:
            token.pop("scope")
        else:
            token["scope"] = returned_scope
        return httpx.Response(200, json=token)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        if allowed:
            renewed = await renew_grant(uid, grant["access"], http)
            assert renewed["scope"] == (returned_scope or saved_scope)
            assert open_grant((await _row()).secret_enc)["access"] == renewed["access"] != grant["access"]
        else:
            with pytest.raises(oauth.OAuthError, match="scope"):
                await renew_grant(uid, grant["access"], http)
            assert (await _row()).secret_enc == sealed


@pytest.mark.parametrize(("scope", "expired", "allowed"), [
    ("ads_mcp_management ads_read unknown_scope", False, False),
    ("ads_mcp_management ads_read unknown_scope", True, False),
    ("ads_read unknown_scope", False, False),
    (None, False, False),
    ("ads_mcp_management ads_read", False, True),
    ("ads_mcp_management ads_read", True, True),
])
async def test_meta_runtime_never_sends_unverified_access(fake, scope, expired, allowed):
    url = oauth.META_ADS_URL
    endpoint = "https://graph.facebook.com/v27.0/oauth/access_token"
    uid = await save_upstream(UpstreamSpec(**(SPEC | {"url": url})))
    grant = fake.grant(resource=url, token_endpoint=endpoint, scope=scope,
                       renew_at=1 if expired else int(time.time()) + 3600,
                       client={"id": "12345", "secret": "", "method": "none"})
    if scope is None:
        grant.pop("scope")
    assert await save_grant(uid, url, grant)
    sealed = (await _row()).secret_enc
    refresh = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == endpoint:
            refresh.append(request)
            return httpx.Response(200, json=fake.issue() | {"scope": "unknown_scope"})
        assert str(request.url) == url and request.headers["authorization"] == "Bearer " + grant["access"]
        return await fake.mcp(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        registry = Registry(http=http)
        try:
            if allowed:
                assert await _call(registry)
                assert len(refresh) == int(expired)
                assert fake.mcp.calls() == ["execute"]
            else:
                with pytest.raises(UpstreamError, match="sign-in required"):
                    await _call(registry)
                await check_all(registry, Catalog(registry))
                card = connector_view(await _row())
                assert card["state"] == "no_secret" and card["error"] == "нужно войти заново"
                assert refresh == [] and fake.mcp.requests == []
            assert (await _row()).secret_enc == sealed
        finally:
            await registry.close()


async def test_valid_token_is_sent_without_touching_the_token_endpoint(fake):
    reg, _ = await _signed_in(fake, renew_at=int(time.time()) + 3000)
    assert (await _call(reg))["content"]
    assert fake.token_calls == []
    await reg.close()


@pytest.mark.parametrize("why", ["early", "401"])
async def test_concurrent_calls_renew_once_and_the_new_grant_is_stored_first(fake, why):
    reg, _ = await _signed_in(fake, renew_at=1 if why == "early" else 0)
    old = fake.refresh
    if why == "401":
        fake.access = "revoked-early"
    fake.token_delay = 0.05
    before = await _row()
    results = await asyncio.gather(*(_call(reg) for _ in range(4)))
    assert len(results) == 4 and len(fake.token_calls) == 1
    assert fake.token_calls[0]["refresh_token"] == old
    row = await _row()
    grant = open_grant(row.secret_enc)
    assert (grant["access"], grant["refresh"]) == (fake.access, fake.refresh) and grant["refresh"] != old
    assert grant["renew_at"] > time.time() + 3000
    # смена токена не правка настроек: клиент, список инструментов и кеш остаются прежними
    assert row.updated_at == before.updated_at
    same = (await reg.upstreams(fresh=True))[0]
    assert same == await reg.find("vera", "cloudflare") and same.secret() == fake.access
    assert fake.mcp.sessions_issued == 1
    await reg.close()


async def test_second_hub_takes_the_stored_token_instead_of_renewing_again(fake):
    first, _ = await _signed_in(fake)
    second = Registry(http=fake.client())
    await _call(second)
    fake.access = "expired"
    await _call(first)
    await _call(second)
    assert len(fake.token_calls) == 1
    await first.close()
    await second.close()


async def test_call_timeout_does_not_lose_the_rotated_refresh_token(fake):
    reg, _ = await _signed_in(fake, renew_at=1)
    fake.token_delay = 0.2
    up = await reg.find("vera", "cloudflare")
    with pytest.raises(UpstreamError) as exc:
        await reg.call(up, "tools/list", {}, timeout_s=0.05)
    assert exc.value.kind == "timeout"
    await reg.close()
    assert open_grant((await _row()).secret_enc)["refresh"] == fake.refresh == "refresh-LEAK-2"


@pytest.mark.parametrize("error", ["invalid_grant", "invalid_client"])
async def test_revoked_login_asks_the_owner_once_and_stops(fake, caplog, error):
    caplog.set_level(logging.DEBUG)
    reg, uid = await _signed_in(fake)
    async with get_session() as s:
        s.add(ConsoleSecretRow(name=login_secret(uid), value_enc="enc1:client", generation=3))
        (await s.get(HubUpstreamRow, uid)).last_ok_at = (await _row()).updated_at
    fake.access = "revoked"
    fake.token_error = httpx.Response(400, json={"error": error, "error_description": "LEAK"})
    for _ in range(3):
        with pytest.raises(UpstreamError, match="sign-in required"):
            await _call(reg)
    assert len(fake.token_calls) == 1
    seen = {}

    async def write(uid, health, *_):
        seen[uid] = health
    await check_all(reg, Catalog(reg), write)
    assert seen == {uid: "needs_login"} and len(fake.token_calls) == 1
    assert connector_state(await _row()) == ("no_secret", "нужно войти заново")
    async with get_session() as s:
        kept = (await s.get(ConsoleSecretRow, login_secret(uid))).value_enc
    assert (kept is None) == (error == "invalid_client")
    assert not any(secret in caplog.text for secret in fake.secrets) and "LEAK" not in caplog.text
    await reg.close()


async def test_outage_keeps_the_login_and_the_old_token(fake):
    reg, _ = await _signed_in(fake, renew_at=1)
    for answer in (httpx.Response(429, json={"error": "temporarily_unavailable"}), httpx.Response(403, text="<html>")):
        fake.token_error = answer
        assert (await _call(reg))["content"]
    assert len(fake.token_calls) == 1  # пауза между попытками
    fake.access = "expired"
    with pytest.raises(UpstreamError, match="retry later"):
        await _call(reg)
    assert (await _row()).secret_enc
    await reg.close()


async def test_fresh_token_refused_by_the_server_is_not_renewed_in_a_loop(fake):
    reg, _ = await _signed_in(fake)
    fake.issue()
    issued = fake.issue

    def broken():
        body = issued()
        fake.access = "server-ignores-its-own-tokens"
        return body
    fake.issue, fake.refresh = broken, open_grant((await _row()).secret_enc)["refresh"]
    for _ in range(3):
        with pytest.raises(UpstreamError, match="credentials"):
            await _call(reg)
    assert len(fake.token_calls) == 1
    await reg.close()


async def test_without_refresh_token_expiry_needs_a_login(fake):
    reg, _ = await _signed_in(fake, refresh="")
    fake.access = "expired"
    with pytest.raises(UpstreamError, match="sign-in required"):
        await _call(reg)
    assert fake.token_calls == []
    await reg.close()


async def test_login_belongs_to_one_address_and_never_becomes_a_key(fake):
    _, uid = await _signed_in(fake)
    await save_upstream(UpstreamSpec(**SPEC, title="Cloudflare"), uid)
    assert (await _row()).secret_enc
    with pytest.raises(HubNameError):
        await save_upstream(UpstreamSpec(**SPEC), uid, secret="typed")
    for change in ({"url": "https://other.example/mcp"}, {"auth_kind": "bearer"}):
        assert await save_grant(uid, URL, fake.grant())
        await save_upstream(UpstreamSpec(**(SPEC | change)), uid)
        assert (await _row()).secret_enc is None
        assert not await save_grant(uid, URL, fake.grant())  # вход, начатый до правки
        await save_upstream(UpstreamSpec(**SPEC), uid)
    await save_upstream(UpstreamSpec(**(SPEC | {"auth_kind": "bearer"})), uid, secret="key")
    await save_upstream(UpstreamSpec(**SPEC), uid)
    assert (await _row()).secret_enc is None
    with pytest.raises(HubNameError, match="https"):
        UpstreamSpec(**(SPEC | {"url": "http://mcp.example/mcp"})).validate()


async def test_no_token_in_views_and_repr(fake):
    reg, _ = await _signed_in(fake)
    row, up = await _row(), await reg.find("vera", "cloudflare")
    shown = repr(up) + json.dumps([upstream_dict(row), connector_view(row)], default=str)
    assert not any(secret in shown for secret in fake.secrets) and "enc1:" not in shown
    await reg.close()


async def test_execute_is_never_treated_as_a_cacheable_read(fake):
    # отметки, с которыми Cloudflare отдаёт свои инструменты
    assert not read_only({"name": "execute", "annotations": {"readOnlyHint": False, "destructiveHint": True}})
    assert not read_only({"name": "search", "annotations": {"readOnlyHint": False, "destructiveHint": False}})


async def test_discovery_and_the_full_scope_request(fake):
    async with fake.client() as http:
        server = await oauth.discover(http, URL)
        client = await oauth.register_client(http, server, "https://my.example/cb")
        params = httpx.URL(oauth.authorize_url(server, client, "s", "v")).params
        assert params["scope"].split() == SCOPES and params["resource"] == URL
        assert params["code_challenge_method"] == "S256"
        assert oauth.client_fits(client, server, "https://my.example/cb")
        assert not oauth.client_fits(client, server, "https://my.example/other")
        assert not oauth.client_fits(client | {"expires_at": 5}, server, "https://my.example/cb")
        fake.resource = None  # старые серверы без метаданных ресурса
        assert (await oauth.discover(http, URL)).resource == ""
        for part, reason in (({"issuer": "https://evil.example"}, "issuer"),
                             ({"code_challenge_methods_supported": ["plain"]}, "unsupported"),
                             ({"registration_endpoint": None}, "unsupported"),
                             ({"authorization_endpoint": "javascript:alert(1)"}, "unsupported")):
            good, fake.meta = fake.meta, fake.meta | part
            with pytest.raises(oauth.OAuthError) as exc:
                await oauth.discover(http, URL)
            assert exc.value.reason == reason
            fake.meta = good
        fake.resource = {"resource": "https://other.example/mcp"}
        with pytest.raises(oauth.OAuthError, match="issuer"):
            await oauth.discover(http, URL)


@pytest.mark.parametrize("issuer,status,code,reason", [
    (oauth.META_ADS_ISSUER, 400, "invalid_client_metadata", "registration_required"),
    (oauth.META_ADS_ISSUER, 400, "invalid_redirect_uri", "client"),
    ("https://other.example", 400, "invalid_client_metadata", "client"),
    (oauth.META_ADS_ISSUER, 503, "invalid_client_metadata", "unavailable"),
    (oauth.META_ADS_ISSUER, 429, "invalid_client_metadata", "unavailable"),
])
async def test_registration_refusal_has_safe_stage_and_status(issuer, status, code, reason):
    server = oauth.AuthServer(issuer, "https://auth.example/authorize",
                              "https://auth.example/token", "https://auth.example/register", "none")

    def respond(request):
        return httpx.Response(status, json={"error": code, "error_description": "SECRET-LEAK"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(oauth.OAuthError) as caught:
            await oauth.register_client(http, server, "https://vera.example/callback")
    assert (caught.value.reason, caught.value.stage, caught.value.status) == (reason, "registration", status)
    assert "SECRET-LEAK" not in str(caught.value)


async def test_meta_target_query_still_rejects_an_old_overbroad_grant(fake):
    url = oauth.META_ADS_URL + "?client=synthetic"
    uid = await save_upstream(UpstreamSpec(**(SPEC | {"url": url})))
    grant = fake.grant(resource=oauth.META_ADS_URL, scope="ads_management unknown_scope",
                       renew_at=int(time.time()) + 3600)
    assert await save_grant(uid, url, grant)

    def unexpected_request(request: httpx.Request) -> httpx.Response:
        pytest.fail("The invalid Meta grant must be rejected before any HTTP request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as http:
        registry = Registry(http=http)
        try:
            with pytest.raises(UpstreamError, match="sign-in required"):
                await _call(registry)
            await check_all(registry, Catalog(registry))
            assert connector_view(await _row())["state"] == "no_secret"
        finally:
            await registry.close()
