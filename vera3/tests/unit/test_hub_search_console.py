"""Read Search Console using the standard Hub registry and a synthetic Google API."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from hub_support import HUB_KEY, row
from vera_hub import upstream_token
from vera_hub.errors import UpstreamError
from vera_hub.upstreams import Registry
from vera_shared.hub.names import HubNameError, normalize_allow, tool_allowed
from vera_shared.hub.search_console import (
    GOOGLE_SEARCH_ISSUER,
    GOOGLE_SEARCH_SCOPE,
    GOOGLE_SEARCH_TOKEN,
    SITES_URL,
    validate_google_search_grant,
)
from vera_shared.hub.secrets import seal
from vera_shared.hub.spec import UpstreamSpec

SITE = "https://example.com/"
PROPERTY = f"{SITES_URL}/https%3A%2F%2Fexample.com%2F"
OTHER_PROPERTY = f"{SITES_URL}/sc-domain%3Aanother.example"
OAUTH_GRANT = {
    "access": "old-access",
    "refresh": "example-refresh",
    "client": {"method": "client_secret_post", "id": "example-client", "secret": "example-secret"},
    "issuer": GOOGLE_SEARCH_ISSUER,
    "token_endpoint": GOOGLE_SEARCH_TOKEN,
    "resource": "",
    "scope": GOOGLE_SEARCH_SCOPE,
    "search_console_url": PROPERTY,
    "issued_at": 1,
    "renew_at": 0,
}


def test_search_console_requires_a_fixed_google_property_and_an_exact_grant():
    values = {"project": "personal", "slug": "searchconsole", "auth_kind": "bearer"}
    assert UpstreamSpec(**values, url=PROPERTY).validate().url == PROPERTY
    assert UpstreamSpec("personal", "searchconsole", url=PROPERTY, auth_kind="oauth").validate().url == PROPERTY
    for url in (SITES_URL, f"{SITES_URL}/https://example.com/", "https://other.invalid/sites/example.com"):
        with pytest.raises(HubNameError, match="Search Console"):
            UpstreamSpec(**values, url=url).validate()
    assert not tool_allowed(["*", "personal"], "personal", "searchconsole", "site_get", actor="dot")
    grant = normalize_allow(["*", "personal/searchconsole"])
    assert tool_allowed(grant, "personal", "searchconsole", "site_get", actor="dot")


@pytest.mark.asyncio
async def test_search_console_hub_transport_limits_reports_to_the_configured_property(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    requests = []

    def google(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer example-fixture"
        if request.method == "GET" and str(request.url) == PROPERTY:
            return httpx.Response(200, json={"siteUrl": SITE, "permissionLevel": "siteOwner"})
        assert request.method == "POST" and str(request.url) == f"{PROPERTY}/searchAnalytics/query"
        assert json.loads(request.content) == {
            "startDate": "2026-06-01", "endDate": "2026-06-30", "dimensions": ["date"], "rowLimit": 100,
            "startRow": 100,
        }
        return httpx.Response(200, json={"rows": [{"keys": ["2026-06-01"], "clicks": 2}]})

    async def load():
        return [row(1, "personal", "searchconsole", PROPERTY, auth_kind="bearer",
                    secret_enc=seal("example-fixture"))]

    registry = Registry(loader=load, http=httpx.AsyncClient(transport=httpx.MockTransport(google)))
    try:
        upstream = await registry.find("personal", "searchconsole")
        tools = (await registry.call(upstream, "tools/list", {}))["tools"]
        assert {tool["name"] for tool in tools} == {"site_get", "search_analytics"}
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
        site = await registry.call(upstream, "tools/call", {"name": "site_get"})
        assert site["structuredContent"]["siteUrl"] == SITE
        query = {"start_date": "2026-06-01", "end_date": "2026-06-30", "dimensions": ["date"], "start_row": 100}
        report = await registry.call(upstream, "tools/call", {"name": "search_analytics", "arguments": query})
        assert report["structuredContent"]["rows"][0]["clicks"] == 2
        refused = await registry.call(upstream, "tools/call", {
            "name": "search_analytics", "arguments": {**query, "site": "https://another.example/"},
        })
        assert refused["isError"] and len(requests) == 2
    finally:
        await registry.close()


@pytest.mark.parametrize("change", [
    {"issuer": "https://other.invalid"},
    {"token_endpoint": f"{GOOGLE_SEARCH_TOKEN}/other"},
    {"scope": f"{GOOGLE_SEARCH_SCOPE} https://www.googleapis.com/auth/webmasters"},
    {"refresh": ""},
    {"client": {**OAUTH_GRANT["client"], "method": "none"}},
    {"search_console_url": "https://example.com/"},
])
def test_search_console_rejects_grants_outside_read_only_google_oauth(change):
    assert validate_google_search_grant(OAUTH_GRANT)
    assert not validate_google_search_grant({**OAUTH_GRANT, **change})


@pytest.mark.asyncio
@pytest.mark.parametrize("retargeted", [False, True])
async def test_search_console_oauth_refreshes_once_for_the_original_property(monkeypatch, retargeted):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    renew = AsyncMock(return_value={**OAUTH_GRANT, "access": "new-access"})
    monkeypatch.setattr(upstream_token, "renew_grant", renew)
    requests = []

    def google(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == PROPERTY
        requests.append(request.headers["Authorization"])
        return httpx.Response(401)

    async def load():
        grant = {**OAUTH_GRANT, "search_console_url": OTHER_PROPERTY if retargeted else PROPERTY}
        return [row(1, "personal", "searchconsole", PROPERTY, auth_kind="oauth",
                    secret_enc=seal(json.dumps(grant)))]

    http = httpx.AsyncClient(transport=httpx.MockTransport(google))
    registry = Registry(loader=load, http=http)
    try:
        upstream = await registry.find("personal", "searchconsole")
        error = "needs a new read-only sign-in" if retargeted else "returned HTTP 401"
        with pytest.raises(UpstreamError, match=error):
            await registry.call(upstream, "tools/call", {"name": "site_get"})
        if retargeted:
            assert not requests
            renew.assert_not_awaited()
        else:
            assert requests == ["Bearer old-access", "Bearer new-access"]
            renew.assert_awaited_once_with(1, "old-access", http, expected_url=PROPERTY)
    finally:
        await registry.close()
