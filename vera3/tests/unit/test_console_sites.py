"""Окно «Сайты»: разбор ответа Cloudflare, кэш, отказы и то, что токен не утекает."""
from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import deps, sites
from dashboard.console.cloudflare_rum import (
    REFUSED,
    UNAVAILABLE,
    AnalyticsError,
    CloudflareRum,
)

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


class GatedRum:
    """Cloudflare, который отвечает по сайту только после `open(host)`. Часы не нужны."""

    def __init__(self) -> None:
        self.gates: dict[str, asyncio.Event] = {}
        self.traffic: list[str] = []
        self.fail: set[str] = set()

    def open(self, host: str) -> None:
        self.gates.setdefault(host, asyncio.Event()).set()

    async def account(self, query: str) -> dict:
        if "WebVitals" in query:
            return VITALS
        host = re.search(r'requestHost: "([^"]+)"', query).group(1)
        self.traffic.append(host)
        await self.gates.setdefault(host, asyncio.Event()).wait()
        if host in self.fail:
            self.fail.discard(host)
            raise AnalyticsError(REFUSED)
        return TRAFFIC


async def settle() -> None:
    """Даёт задачам дойти до ожидания: только переключения цикла, без таймеров."""
    for _ in range(20):
        await asyncio.sleep(0)


def gated() -> tuple[GatedRum, sites.CachedRumAnalytics]:
    rum = GatedRum()
    return rum, sites.CachedRumAnalytics(rum, "acc")


async def test_slow_site_does_not_hold_another_site():
    rum, port = gated()
    slow = asyncio.create_task(port.report("slow.example", 7))
    fast = asyncio.create_task(port.report("fast.example", 7))
    await settle()
    rum.open("fast.example")
    await settle()
    # при общем замке быстрый сайт стоял бы за медленным
    assert fast.done() and (await fast).host == "fast.example"
    assert not slow.done()
    rum.open("slow.example")
    assert (await slow).host == "slow.example"
    assert sorted(rum.traffic) == ["fast.example", "slow.example"]
    assert port._inflight == {}


async def test_same_site_and_period_share_one_fetch():
    rum, port = gated()
    first = asyncio.create_task(port.report("zapleo.com", 7))
    second = asyncio.create_task(port.report("zapleo.com", 7))
    other_period = asyncio.create_task(port.report("zapleo.com", 30))
    await settle()
    assert rum.traffic == ["zapleo.com", "zapleo.com"]  # 7 и 30 дней — разные походы
    rum.open("zapleo.com")
    a, b, c = await asyncio.gather(first, second, other_period)
    assert a is b and c.days == 30
    assert await port.report("zapleo.com", 7) is a  # из кэша, без нового похода
    assert len(rum.traffic) == 2 and port._inflight == {}


async def test_cancelled_first_waiter_does_not_drop_the_second():
    rum, port = gated()
    first = asyncio.create_task(port.report("zapleo.com", 7))
    second = asyncio.create_task(port.report("zapleo.com", 7))
    await settle()
    first.cancel()
    await settle()
    rum.open("zapleo.com")
    view = await second
    assert first.cancelled() and view.views == 10
    assert rum.traffic == ["zapleo.com"] and port._inflight == {}


async def test_failure_reaches_every_waiter_and_is_not_cached():
    rum, port = gated()
    rum.fail.add("zapleo.com")
    waiters = [asyncio.create_task(port.report("zapleo.com", 7)) for _ in range(2)]
    await settle()
    rum.open("zapleo.com")
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(r, AnalyticsError) and str(r) == REFUSED for r in results)
    assert rum.traffic == ["zapleo.com"] and port._inflight == {} and port._cache == {}
    view = await port.report("zapleo.com", 7)  # следующий запрос идёт в Cloudflare заново
    assert view.views == 10 and rum.traffic == ["zapleo.com", "zapleo.com"]


async def test_failure_without_waiters_leaves_no_trace(caplog):
    rum, port = gated()
    rum.fail.add("zapleo.com")
    only = asyncio.create_task(port.report("zapleo.com", 7))
    await settle()
    only.cancel()
    await settle()
    rum.open("zapleo.com")
    await settle()
    assert port._inflight == {} and port._cache == {}
    assert "exception was never retrieved" not in caplog.text
