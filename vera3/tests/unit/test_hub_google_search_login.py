"""The separate Google grant is stored only after consent and a matching property read."""
from __future__ import annotations

import asyncio
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console.vera import hub_login
from dashboard.console.vera.gate import PREFIX
from hub_support import HUB_KEY
from vera_shared.hub.google_grant import GOOGLE_TOKEN
from vera_shared.hub.repo_oauth import LoginRequired, open_grant, renew_grant
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.search_console import (
    GOOGLE_SEARCH_SCOPE,
    SITES_URL,
)
from vera_shared.hub.spec import UpstreamSpec

pytestmark = pytest.mark.asyncio
START, BACK = f"{PREFIX}/hub/oauth/start", f"{PREFIX}/hub/oauth/callback"
SITE = "sc-domain:example.invalid"
URL = f"{SITES_URL}/sc-domain%3Aexample.invalid"
CLIENT_ID, APP_SECRET = "fake-google-app", "fake-google-secret"


def spec(url: str = URL) -> UpstreamSpec:
    return UpstreamSpec("personal", "searchconsole", url=url, auth_kind="oauth")


class Google:
    def __init__(self) -> None:
        self.scopes = GOOGLE_SEARCH_SCOPE
        self.refresh = "fake-refresh"
        self.site = SITE
        self.permission = "siteRestrictedUser"
        self.status = 200
        self.calls = []

    def request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, str(request.url)))
        if str(request.url) == GOOGLE_TOKEN:
            data = parse_qs(request.content.decode())
            assert data["client_id"] == [CLIENT_ID] and data["client_secret"] == [APP_SECRET]
            if data["grant_type"] == ["authorization_code"]:
                assert data["redirect_uri"] == ["https://my.example/api/vera/hub/oauth/callback"]
                assert data["code_verifier"]
            return httpx.Response(200, json={"access_token": "fake-access", "refresh_token": self.refresh,
                                             "scope": self.scopes, "token_type": "Bearer", "expires_in": 3600})
        assert request.method == "GET" and str(request.url) == URL
        assert request.headers["authorization"] == "Bearer fake-access"
        return httpx.Response(self.status, json={"siteUrl": self.site, "permissionLevel": self.permission})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.request), trust_env=False)


@pytest_asyncio.fixture
async def google(monkeypatch, sqlite_db) -> Google:
    for key, value in {"HUB_SECRET_KEY": HUB_KEY, "CONSOLE_BASE_URL": "https://my.example",
                       "GSC_OAUTH_CLIENT_ID": CLIENT_ID, "GSC_OAUTH_CLIENT_SECRET": APP_SECRET}.items():
        monkeypatch.setenv(key, value)
    installed = Google()
    monkeypatch.setattr(hub_login, "_client", installed.client)
    await save_upstream(spec())
    return installed


async def _begin(owner: httpx.AsyncClient) -> httpx.QueryParams:
    response = await owner.post(START, json={"id": 1})
    assert response.status_code == 200
    url = httpx.URL(response.json()["url"])
    assert url.host == "accounts.google.com" and url.path == "/o/oauth2/v2/auth"
    return url.params


async def _grant() -> str | None:
    return (await list_upstreams())[0].secret_enc


async def test_consent_checks_exact_property_and_seals_the_separate_grant(google, caplog):
    async with client(console_app()) as owner:
        params = await _begin(owner)
        assert params["scope"] == GOOGLE_SEARCH_SCOPE
        assert params["access_type"] == "offline" and params["include_granted_scopes"] == "false"
        assert params["code_challenge_method"] == "S256" and params["code_challenge"]
        assert params["client_id"] == CLIENT_ID and "client_secret" not in params
        assert google.calls == []
        callback = {"state": params["state"], "code": "fake-code"}
        accepted = await owner.get(BACK, params=callback)
        assert accepted.status_code == 200
        assert (await owner.get(BACK, params=callback)).status_code == 403
    assert google.calls == [("POST", GOOGLE_TOKEN), ("GET", URL)]
    encrypted = await _grant()
    assert encrypted and encrypted.startswith("enc1:")
    grant = open_grant(encrypted)
    assert grant["search_console_url"] == URL and grant["scope"] == GOOGLE_SEARCH_SCOPE
    assert grant["refresh"] == "fake-refresh"
    assert all(token not in accepted.text + caplog.text for token in (APP_SECRET, "fake-access", "fake-refresh"))


@pytest.mark.parametrize(("attribute", "invalid", "calls"), [
    ("scopes", f"{GOOGLE_SEARCH_SCOPE} https://www.googleapis.com/auth/webmasters", 1),
    ("refresh", "", 1),
    ("site", "sc-domain:different.invalid", 2),
    ("permission", "siteUnverifiedUser", 2),
    ("status", 403, 2),
])
async def test_unusable_consent_cannot_be_saved(google, attribute, invalid, calls):
    setattr(google, attribute, invalid)
    async with client(console_app()) as owner:
        params = await _begin(owner)
        result = await owner.get(BACK, params={"state": params["state"], "code": "fake-code"})
    assert result.status_code == 422 and len(google.calls) == calls and await _grant() is None


async def test_missing_registered_client_does_not_attempt_discovery(google, monkeypatch):
    monkeypatch.delenv("GSC_OAUTH_CLIENT_SECRET")
    async with client(console_app()) as owner:
        result = await owner.post(START, json={"id": 1})
    assert result.status_code == 422 and google.calls == []


async def test_new_search_console_consent_fences_an_older_exchanged_callback(google, monkeypatch):
    exchanged, finish = asyncio.Event(), asyncio.Event()
    verify = hub_login.hub_google.verify_property

    async def pause_first(http, google, url, grant):
        await verify(http, google, url, grant)
        if grant["refresh"] == "fake-refresh":
            exchanged.set()
            await finish.wait()

    monkeypatch.setattr(hub_login.hub_google, "verify_property", pause_first)
    async with client(console_app()) as owner:
        first = await _begin(owner)
        delayed = asyncio.create_task(owner.get(BACK, params={"state": first["state"], "code": "first"}))
        try:
            await asyncio.wait_for(exchanged.wait(), timeout=5)
            google.refresh = "new-refresh"
            second = await _begin(owner)
            assert (await owner.get(BACK, params={"state": second["state"], "code": "second"})).status_code == 200
            saved = await _grant()
            assert saved is not None and open_grant(saved)["refresh"] == "new-refresh"
        finally:
            finish.set()
            old = await delayed
        assert old.status_code == 409 and await _grant() == saved


async def test_refresh_rejects_a_wider_grant_and_ignores_retargeted_property(google):
    async with client(console_app()) as owner:
        params = await _begin(owner)
        assert (await owner.get(BACK, params={"state": params["state"], "code": "fake-code"})).status_code == 200
    google.scopes = f"{GOOGLE_SEARCH_SCOPE} https://www.googleapis.com/auth/webmasters"
    async with google.client() as http:
        with pytest.raises(LoginRequired):
            await renew_grant(1, "fake-access", http, expected_url=URL)
        assert await _grant() is None and google.calls[-1] == ("POST", GOOGLE_TOKEN)
        calls = len(google.calls)
        await save_upstream(spec(f"{SITES_URL}/sc-domain%3Aother.invalid"), upstream_id=1)
        with pytest.raises(LoginRequired):
            await renew_grant(1, "fake-access", http, expected_url=URL)
        assert len(google.calls) == calls
