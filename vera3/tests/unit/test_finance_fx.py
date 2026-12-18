"""Текущие курсы: запись без дублей, поиск с источником и временем, явный пропуск, сборщики."""
from datetime import date
from decimal import Decimal

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.finance import fx_repo, fx_service, ledger
from dashboard.console.finance import fx_sources as src

pytestmark = pytest.mark.asyncio
D = date(2026, 12, 10)


async def seed():
    await fx_repo.upsert(D, [("USD", "UAH", Decimal("45.3"), src.MONOBANK), ("USD", "VND", Decimal(26000), src.CURRENCY_API),
                             ("BTC", "USDT", Decimal(90000), src.BYBIT)])


async def test_upsert_updates_same_day(sqlite_db):
    await seed()
    await fx_repo.upsert(D, [("USD", "UAH", Decimal(46), src.MONOBANK)])
    r = await fx_repo.lookup(D, "usd", "uah")
    assert (r["rate"], r["source"], r["gap"]) == ("46", "monobank", False) and r["fetched_at"]


async def test_lookup_inverse_cross_and_stablecoin_note(sqlite_db):
    await seed()
    assert (await fx_repo.lookup(D, "UAH", "USD"))["rate"] == str((1 / Decimal("45.3")).quantize(Decimal("1e-10")).normalize())
    cross = await fx_repo.lookup(D, "UAH", "VND")
    assert cross["source"] == "monobank+currency-api"
    btc = await fx_repo.lookup(D, "BTC", "USD")
    assert btc["rate"] == "90000" and btc["notes"] == ["USDT=USD"]
    assert (await fx_repo.lookup(D, "EUR", "VND"))["gap"] is True


async def test_endpoint_serves_today(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: D)
    await seed()
    async with client(console_app()) as c:
        ok = (await c.get("/console/api/finance/fx", params={"base": "USD", "quote": "UAH"})).json()
        assert ok["source"] == "monobank" and ok["day"] == "2026-12-10"
        assert (await c.get("/console/api/finance/fx", params={"base": "USD", "quote": "JPY"})).json()["gap"] is True


def mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_sources_parse(monkeypatch):
    def handler(req):
        url = str(req.url)
        if "monobank" in url:
            return httpx.Response(200, json=[{"currencyCodeA": 840, "currencyCodeB": 980, "rateBuy": 45.0, "rateSell": 45.4},
                                             {"currencyCodeA": 978, "currencyCodeB": 840, "rateCross": 1.07}])
        if "jsdelivr" in url:
            return httpx.Response(200, json={"usd": {"vnd": 26100}})
        return httpx.Response(200, json={"result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "90000.5"}]}})
    mock(monkeypatch, handler)
    assert await src.monobank() == [("USD", "UAH", Decimal("45.2"), "monobank")]
    assert await src.usd_vnd() == [("USD", "VND", Decimal(26100), "currency-api")]
    assert await src.bybit(("BTC", "ETH")) == [("BTC", "USDT", Decimal("90000.5"), "bybit")]


async def test_collect_survives_source_failure(sqlite_db, monkeypatch):
    async def ok():
        return [("USD", "UAH", Decimal(45), "monobank")]

    async def bad():
        raise httpx.ConnectError("x")
    monkeypatch.setattr(ledger, "today", lambda: D)
    monkeypatch.setattr(src, "monobank", ok)
    monkeypatch.setattr(src, "usd_vnd", bad)
    monkeypatch.setattr(src, "bybit", bad)
    report = await fx_service.collect()
    assert report["monobank"] == 1 and report["bybit"].startswith("ошибка")
    assert (await fx_repo.lookup(D, "USD", "UAH"))["rate"] == "45"
