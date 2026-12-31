"""GA4 through the Hub: one property, read-only consent, bounded reports."""
from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.vera import hub_login
from dashboard.console.vera.gate import PREFIX
from hub_support import HUB_KEY, row
from vera_hub.errors import UpstreamError
from vera_hub.upstreams import Registry
from vera_shared.hub.google_analytics import DATA_URL, GOOGLE_ANALYTICS_SCOPE
from vera_shared.hub.google_grant import GOOGLE_ISSUER, GOOGLE_TOKEN
from vera_shared.hub.names import HubNameError, normalize_allow, tool_allowed
from vera_shared.hub.repo_oauth import open_grant, save_grant
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.secrets import seal
from vera_shared.hub.spec import UpstreamSpec

URL = f"{DATA_URL}/properties/123456"
GRANT = {
    "access": "example-access", "refresh": "example-refresh",
    "client": {"method": "client_secret_post", "id": "example-client", "secret": "example-secret"},
    "issuer": GOOGLE_ISSUER, "token_endpoint": GOOGLE_TOKEN, "resource": "", "scope": GOOGLE_ANALYTICS_SCOPE,
    "analytics_url": URL, "issued_at": 1, "renew_at": 0,
}
QUERY = {"start_date": "2026-10-01", "end_date": "2026-12-30", "metrics": ["sessions"], "dimensions": ["country"]}


def test_analytics_needs_one_property_and_an_exact_grant():
    assert UpstreamSpec("personal", "analytics", url=URL, auth_kind="oauth").validate().url == URL
    for url in (DATA_URL, f"{DATA_URL}/properties/0", f"{URL}:runReport", f"{URL}/../7", "https://other.invalid/1"):
        with pytest.raises(HubNameError, match="Google Analytics"):
            UpstreamSpec("personal", "analytics", url=url, auth_kind="oauth").validate()
    assert not tool_allowed(["*", "personal"], "personal", "analytics", "run_report", actor="dot")
    assert tool_allowed(normalize_allow(["*", "personal/analytics"]), "personal", "analytics", "run_report", actor="dot")


async def _registry(handler, grant=GRANT) -> Registry:
    async def load():
        return [row(1, "personal", "analytics", URL, auth_kind="oauth", secret_enc=seal(json.dumps(grant)))]

    return Registry(loader=load, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.asyncio
async def test_reports_stay_inside_the_configured_property(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    calls = []

    def google(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        assert request.headers["Authorization"] == "Bearer example-access"
        if request.method == "GET":
            return httpx.Response(200, json={"dimensions": [{"apiName": "country", "description": "x"}],
                                             "metrics": [{"apiName": "sessions"}]})
        assert json.loads(request.content) == {
            "dateRanges": [{"startDate": "2026-10-01", "endDate": "2026-12-30"}], "metrics": [{"name": "sessions"}],
            "dimensions": [{"name": "country"}], "limit": "100", "offset": "0"}
        return httpx.Response(200, json={"rowCount": 1})

    registry = await _registry(google)
    try:
        upstream = await registry.find("personal", "analytics")
        tools = (await registry.call(upstream, "tools/list", {}))["tools"]
        assert {tool["name"] for tool in tools} == {"report_fields", "run_report"}
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)

        async def call(name, arguments):
            return await registry.call(upstream, "tools/call", {"name": name, "arguments": arguments})

        fields = await call("report_fields", {})
        assert fields["structuredContent"] == {"dimensions": ["country"], "metrics": ["sessions"]}
        assert (await call("run_report", QUERY))["structuredContent"]["rowCount"] == 1
        for change in ({"property": "properties/7"}, {"metrics": []}, {"metrics": ["bad name"]}, {"limit": 10_001},
                       {"limit": True}, {"start_date": "2027-01-01"}, {"start_date": "90daysAgo"},
                       {"dimensions": ["country", "country"]}):
            assert (await call("run_report", {**QUERY, **change}))["isError"], change
        assert (await call("report_fields", {"property": "7"}))["isError"]
        assert calls == [("GET", f"{URL}/metadata"), ("POST", f"{URL}:runReport")]
    finally:
        await registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"analytics_url": f"{DATA_URL}/properties/7"},
    {"scope": f"{GOOGLE_ANALYTICS_SCOPE} https://www.googleapis.com/auth/analytics.edit"},
])
async def test_foreign_or_wider_grant_is_never_sent(monkeypatch, change):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    calls = []
    registry = await _registry(lambda request: calls.append(request) or httpx.Response(200, json={}),
                               {**GRANT, **change})
    try:
        upstream = await registry.find("personal", "analytics")
        with pytest.raises(UpstreamError, match="needs a new read-only sign-in"):
            await registry.call(upstream, "tools/call", {"name": "report_fields"})
        assert not calls
    finally:
        await registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "answered", "status"), [
    (GOOGLE_ANALYTICS_SCOPE, "properties/123456/metadata", 200),
    (GOOGLE_ANALYTICS_SCOPE, "properties/7/metadata", 422),
    (f"{GOOGLE_ANALYTICS_SCOPE} https://www.googleapis.com/auth/analytics.edit", "properties/123456/metadata", 422),
])
async def test_sign_in_asks_only_for_reading_and_checks_the_property(monkeypatch, sqlite_db, scope, answered, status):
    for key, value in {"HUB_SECRET_KEY": HUB_KEY, "CONSOLE_BASE_URL": "https://my.example",
                       "GSC_OAUTH_CLIENT_ID": "example-client", "GSC_OAUTH_CLIENT_SECRET": "example-secret"}.items():
        monkeypatch.setenv(key, value)

    def google(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GOOGLE_TOKEN:
            assert parse_qs(request.content.decode())["client_id"] == ["example-client"]
            return httpx.Response(200, json={"access_token": "example-access", "refresh_token": "example-refresh",
                                             "scope": scope, "token_type": "Bearer", "expires_in": 3600})
        assert str(request.url) == f"{URL}/metadata"
        return httpx.Response(200, json={"name": answered})

    monkeypatch.setattr(hub_login, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(google)))
    await save_upstream(UpstreamSpec("personal", "analytics", url=URL, auth_kind="oauth"))
    async with client(console_app()) as owner:
        started = await owner.post(f"{PREFIX}/hub/oauth/start", json={"id": 1})
        params = httpx.URL(started.json()["url"]).params
        assert params["scope"] == GOOGLE_ANALYTICS_SCOPE and params["include_granted_scopes"] == "false"
        result = await owner.get(f"{PREFIX}/hub/oauth/callback", params={"state": params["state"], "code": "fake"})
    assert result.status_code == status
    saved = (await list_upstreams())[0].secret_enc
    assert (open_grant(saved)["analytics_url"] == URL) if status == 200 else saved is None


@pytest.mark.asyncio
async def test_analytics_grant_cannot_land_on_search_console(monkeypatch, sqlite_db):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    site = "https://www.googleapis.com/webmasters/v3/sites/sc-domain%3Aexample.invalid"
    search = await save_upstream(UpstreamSpec("personal", "searchconsole", url=site, auth_kind="oauth"))
    assert not await save_grant(search, site, GRANT)
