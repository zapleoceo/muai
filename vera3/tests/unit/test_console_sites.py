"""Окно «Сайты»: разбор ответа Cloudflare, кэш, отказы и то, что токен не утекает."""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import deps, sites
from dashboard.console.cloudflare_rum import REFUSED, UNAVAILABLE, CloudflareRum

# пульт проверяет отзыв входа в БД на каждом запросе
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
TOKEN = "cf-secret-token-value"
PATH = "/console/api/sites"


def group(views: int, visits: int, **dimensions: str) -> dict:
    return {"count": views, "sum": {"visits": visits}, "dimensions": dimensions}


TRAFFIC = {
    "hosts": [group(10, 7, requestHost="zapleo.com")], "totals": [group(10, 7)],
    "pages": [group(6, 4, requestPath="/")], "referrers": [group(3, 3, refererHost="")],
    "countries": [group(5, 5, countryName="ID")],
}
VITALS = {"vitals": [{"quantiles": {
    "largestContentfulPaintP75": 2_400_000, "interactionToNextPaintP75": 180_000,
    "cumulativeLayoutShiftP75": 0.05, "firstContentfulPaintP75": None,
    "timeToFirstByteP75": 90_000}}]}


def reply(account: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": {"viewer": {"accounts": [account]}}, "errors": None})


def analytics(handler) -> sites.CachedRumAnalytics:
    return sites.CachedRumAnalytics(
        CloudflareRum(TOKEN, transport=httpx.MockTransport(handler)), "acc")


def app_with(port: sites.SiteAnalytics):
    app = console_app()
    app.dependency_overrides[deps.site_analytics] = lambda: port
    return app


async def test_report_is_parsed_cached_and_never_carries_the_token():
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        queries.append(json.loads(request.content)["query"])
        return reply(VITALS if "WebVitals" in queries[-1] else TRAFFIC)

    async with client(app_with(analytics(handler))) as c:
        first = await c.get(f"{PATH}?host=zapleo.com&days=7")
        again = await c.get(f"{PATH}?host=zapleo.com&days=7")
    view = first.json()
    assert len(queries) == 2 and again.json() == view
    assert 'requestHost: "zapleo.com"' in queries[0] and "bot: 0" in queries[0]
    assert (view["visits"], view["views"], view["hosts"]) == (7, 10, ["zapleo.com"])
    assert view["referrers"][0]["name"] == "—" and view["countries"][0]["name"] == "ID"
    assert view["vitals"] == {"lcp_ms": 2400.0, "inp_ms": 180.0, "cls": 0.05,
                              "fcp_ms": None, "ttfb_ms": 90.0}
    assert TOKEN not in first.text


async def test_vitals_refusal_keeps_the_traffic(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if "WebVitals" in request.content.decode():
            return httpx.Response(200, json={"errors": [{"message": "unknown field"}]})
        return reply(TRAFFIC)

    caplog.set_level(logging.DEBUG)
    view = await analytics(handler).report("zapleo.com", 1)
    assert view.views == 10 and view.vitals is None and view.vitals_error == REFUSED
    assert "unknown field" not in caplog.text


@pytest.mark.parametrize(("response", "said"), [
    (httpx.Response(403, json={"errors": [{"message": "not authorized acc-42"}]}), REFUSED),
    (httpx.Response(200, text="<html>"), UNAVAILABLE),
    (httpx.Response(200, json={"data": None}), REFUSED),
])
async def test_upstream_failure_is_a_fixed_502_without_provider_details(response, said, caplog):
    caplog.set_level(logging.DEBUG)
    async with client(app_with(analytics(lambda _: response))) as c:
        failed = await c.get(PATH)
    assert failed.status_code == 502 and failed.json() == {"detail": said}
    assert "acc-42" not in caplog.text and "not authorized" not in caplog.text
    assert "cloudflare rum" in caplog.text


@pytest.mark.parametrize("account", [
    {"hosts": "x", "totals": [], "pages": [], "referrers": [], "countries": []},
    {"hosts": [{"count": 1}], "totals": [], "pages": [], "referrers": [], "countries": []},
    {"totals": [{"count": "many"}]},
])
async def test_odd_report_shapes_are_a_fixed_502(account):
    async with client(app_with(analytics(lambda _: reply(account)))) as c:
        failed = await c.get(PATH)
    assert failed.status_code == 502 and failed.json() == {"detail": REFUSED}


async def test_without_a_token_the_window_says_not_connected(sqlite_db, monkeypatch):
    monkeypatch.delenv("CF_ANALYTICS_TOKEN", raising=False)
    outgoing: list[httpx.Request] = []
    real_send = httpx.AsyncClient.send

    async def spy(self, request, *args, **kwargs):
        if request.url.host != "testserver":
            outgoing.append(request)
        return await real_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", spy)
    async with client(console_app()) as c:
        view = (await c.get(PATH)).json()
        assert (await c.get(f"{PATH}?host=a%22b")).status_code == 422
        assert (await c.get(f"{PATH}?days=400")).status_code == 422
    assert view["available"] is False and view["hint"] == sites.NOT_CONNECTED
    assert outgoing == []
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get(PATH)).status_code == 401


async def test_a_token_selects_the_cached_adapter_and_keeps_it_while_unchanged(
        sqlite_db, monkeypatch):
    monkeypatch.setenv("CF_ANALYTICS_TOKEN", TOKEN)
    monkeypatch.setattr(sites, "_analytics", None)
    first = await sites.get_analytics()
    assert isinstance(first, sites.CachedRumAnalytics) and await sites.get_analytics() is first
    monkeypatch.setenv("CF_ANALYTICS_TOKEN", f"{TOKEN}-new")
    assert await sites.get_analytics() is not first
    monkeypatch.delenv("CF_ANALYTICS_TOKEN")
    assert isinstance(await sites.get_analytics(), sites.NotConnectedAnalytics)
