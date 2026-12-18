"""Текущие курсы: время котировки источника, пометка «не обновился», реальный USDT, независимость источников."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.finance import fx_repo, fx_service
from dashboard.console.finance import fx_sources as src

pytestmark = pytest.mark.asyncio


def fresh(**ago):
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(**ago)


async def seed(mono_age=None, usdt=True):
    mono_age = mono_age or timedelta(minutes=5)
    rows = [("USD", "UAH", Decimal("45.3"), src.MONOBANK, fresh(seconds=mono_age.total_seconds())),
            ("USD", "VND", Decimal(26000), src.CURRENCY_API, fresh(hours=3)),
            ("BTC", "USDT", Decimal(90000), src.BYBIT, fresh(minutes=1))]
    if usdt:
        rows.append(("USD", "USDT", Decimal("1.002"), src.CURRENCY_API, fresh(hours=3)))
    await fx_repo.upsert(rows)


async def test_upsert_updates_rate_and_quote_time(sqlite_db):
    await seed()
    await fx_repo.upsert([("USD", "UAH", Decimal(46), src.MONOBANK, fresh(minutes=1))])
    r = await fx_repo.lookup("usd", "uah")
    assert (r["rate"], r["source"], r["stale"], r["gap"]) == ("46", "monobank", False, False) and r["quoted_at"]


async def test_late_older_response_does_not_overwrite_newer_quote(sqlite_db):
    await seed()
    await fx_repo.upsert([("USD", "UAH", Decimal(1), src.MONOBANK, fresh(hours=2))])
    assert (await fx_repo.lookup("USD", "UAH"))["rate"] == "45.3"


async def test_old_quote_is_flagged_not_updated_instead_of_passed_as_today(sqlite_db):
    await seed(mono_age=timedelta(days=1))
    r = await fx_repo.lookup("USD", "UAH")
    assert r["stale"] is True and r["rate"] == "45.3" and r["reason"].startswith("не обновился")
    assert (await fx_repo.lookup("USD", "VND"))["stale"] is False


async def test_fresh_source_beats_priority_of_stale_one(sqlite_db):
    await seed(mono_age=timedelta(days=1))
    await fx_repo.upsert([("USD", "UAH", Decimal(47), src.BYBIT, fresh(minutes=1))])
    r = await fx_repo.lookup("USD", "UAH")
    assert (r["rate"], r["source"], r["stale"]) == ("47", "bybit", False)


async def test_cross_and_real_usdt_quote(sqlite_db):
    await seed()
    cross = await fx_repo.lookup("UAH", "VND")
    assert cross["source"] == "monobank+currency-api" and cross["approximate"] is False
    btc = await fx_repo.lookup("BTC", "USD")
    assert btc["approximate"] is False and "notes" not in btc
    assert Decimal(btc["rate"]) == (Decimal(90000) / Decimal("1.002")).quantize(Decimal("1e-10")).normalize()
    assert btc["source"] == "bybit+currency-api"


async def test_usdt_without_real_quote_is_explicitly_approximate(sqlite_db):
    await seed(usdt=False)
    btc = await fx_repo.lookup("BTC", "USD")
    assert btc["rate"] == "90000" and btc["approximate"] is True and btc["notes"]


async def test_missing_pair_is_gap(sqlite_db):
    await seed()
    r = await fx_repo.lookup("EUR", "VND")
    assert r["gap"] is True and r["rate"] is None


async def test_endpoint(sqlite_db):
    await seed()
    async with client(console_app()) as c:
        ok = (await c.get("/console/api/finance/fx", params={"base": "USD", "quote": "UAH"})).json()
        assert ok["source"] == "monobank" and ok["stale"] is False
        assert (await c.get("/console/api/finance/fx", params={"base": "USD", "quote": "x"})).status_code == 422


def mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_sources_keep_source_quote_time(monkeypatch):
    def handler(req):
        url = str(req.url)
        if "monobank" in url:
            return httpx.Response(200, json=[{"currencyCodeA": 840, "currencyCodeB": 980, "date": 1797572173,
                                              "rateBuy": 45.0, "rateSell": 45.4}])
        if "jsdelivr" in url:
            return httpx.Response(200, json={"date": "2026-12-17", "usd": {"vnd": 26100, "usdt": 1.001}})
        return httpx.Response(200, json={"time": 1797602598580,
                                         "result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "90000.5"}]}})
    mock(monkeypatch, handler)
    (base, quote, rate, source, at), = await src.monobank()
    assert (base, quote, rate, source, at) == ("USD", "UAH", Decimal("45.2"), "monobank", datetime(2026, 12, 18, 5, 36, 13))
    vnd, usdt = await src.usd_vnd()
    assert vnd[2] == Decimal(26100) and usdt[1] == "USDT" and vnd[4] == datetime(2026, 12, 17)
    (coin, _, price, _, at), = await src.bybit(("BTC", "ETH"))
    assert (coin, price) == ("BTC", Decimal("90000.5")) and at.year == 2026


async def test_failed_source_keeps_previous_quote_flagged_and_others_run(sqlite_db, monkeypatch):
    await seed(mono_age=timedelta(days=1))

    async def bad():
        raise httpx.ConnectError("x")

    async def ok():
        return [("USD", "VND", Decimal(27000), "currency-api", fresh(minutes=1))]
    monkeypatch.setattr(src, "monobank", bad)
    monkeypatch.setattr(src, "usd_vnd", ok)
    monkeypatch.setattr(src, "bybit", bad)
    report = await fx_service.collect()
    assert report["currency-api"] == 1 and report["monobank"].startswith("ошибка")
    assert (await fx_repo.lookup("USD", "VND"))["rate"] == "27000"
    assert (await fx_repo.lookup("USD", "UAH"))["stale"] is True
