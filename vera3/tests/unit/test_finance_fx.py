"""Курсы валют: запись без дублей, поиск на дату с источником, явный пропуск, охват остатков."""
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.finance import fx_repo, fx_service
from dashboard.console.finance import fx_sources as src
from dashboard.console.studio_team import state as st

pytestmark = pytest.mark.asyncio
D = date(2026, 12, 10)


async def seed():
    await fx_repo.upsert([
        (D, "USD", "UAH", Decimal("45.25"), src.NBU), (D, "USD", "UAH", Decimal("45.30"), src.MONOBANK),
        (D, "EUR", "UAH", Decimal("52.5"), src.NBU), (D, "USD", "VND", Decimal(26000), src.CURRENCY_API),
        (D, "BTC", "USDT", Decimal(90000), src.BYBIT)])


async def test_upsert_idempotent_and_keeps_first_unless_replace(sqlite_db):
    await seed()
    assert await fx_repo.upsert([(D, "USD", "UAH", Decimal(1), src.NBU)]) == 1
    assert (await fx_repo.lookup(D, "USD", "UAH", src.NBU))["rate"] == "45.25"
    await fx_repo.upsert([(D, "USD", "UAH", Decimal(46), src.NBU)], replace=True)
    assert (await fx_repo.lookup(D, "USD", "UAH", src.NBU))["rate"] == "46"


async def test_lookup_direct_inverse_cross_and_source(sqlite_db):
    await seed()
    direct = await fx_repo.lookup(D, "usd", "uah")
    assert (direct["rate"], direct["source"], direct["gap"]) == ("45.3", "monobank", False)
    inv = await fx_repo.lookup(D, "UAH", "USD", src.NBU)
    assert inv["source"] == "nbu" and Decimal(inv["rate"]) == (1 / Decimal("45.25")).quantize(Decimal("1e-10"))
    cross = await fx_repo.lookup(D, "UAH", "VND")
    assert cross["source"] == "monobank+currency-api"
    assert Decimal(cross["rate"]) == (Decimal(26000) / Decimal("45.30")).quantize(Decimal("1e-10")).normalize()
    assert (await fx_repo.lookup(D, "EUR", "VND"))["gap"] is True  # EUR/USD нет — пути нет, не выдумываем
    assert (await fx_repo.lookup(D, "USD", "USD"))["rate"] == "1"


async def test_crypto_to_usd_notes_stablecoin_assumption(sqlite_db):
    await seed()
    r = await fx_repo.lookup(D, "BTC", "USD")
    assert r["rate"] == "90000" and r["notes"] == ["USDT=USD"] and r["source"] == "bybit"


async def test_missing_date_is_explicit_gap_not_substitution(sqlite_db):
    await seed()
    r = await fx_repo.lookup(date(2026, 12, 11), "USD", "UAH")
    assert r["gap"] is True and r["rate"] is None and r["source"] is None and r["reason"]


async def test_coverage_reports_rate_or_gap_per_balance_date(sqlite_db):
    await seed()
    out = await fx_repo.coverage({"UAH": {D, date(2026, 12, 11)}, "USD": {D}, "VND": {D}},
                                 date(2026, 12, 1), date(2026, 12, 31))
    assert out["checked"] == 4 and out["covered"] == 3
    assert out["gaps"] == [{"day": "2026-12-11", "currency": "UAH"}]


async def test_endpoint_returns_rate_and_validates(sqlite_db):
    await seed()
    async with client(console_app()) as c:
        ok = await c.get("/console/api/finance/fx", params={"day": "2026-12-10", "base": "USD", "quote": "UAH"})
        assert ok.status_code == 200 and ok.json()["source"] == "monobank"
        gap = await c.get("/console/api/finance/fx", params={"day": "2026-01-01", "base": "USD", "quote": "UAH"})
        assert gap.json()["gap"] is True
        bad = await c.get("/console/api/finance/fx", params={"day": "x", "base": "USD", "quote": "UAH"})
        assert bad.status_code == 422


def mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_nbu_and_monobank_parsing(monkeypatch):
    def handler(req):
        if "bank.gov.ua" in str(req.url):
            return httpx.Response(200, json=[{"exchangedate": "03.12.2026", "rate_per_unit": 45.2138}])
        return httpx.Response(200, json=[
            {"currencyCodeA": 840, "currencyCodeB": 980, "rateBuy": 45.0, "rateSell": 45.4},
            {"currencyCodeA": 978, "currencyCodeB": 840, "rateCross": 1.07}])
    mock(monkeypatch, handler)
    rows = await src.nbu(date(2026, 12, 3), date(2026, 12, 3))
    assert (date(2026, 12, 3), "USD", "UAH", Decimal("45.2138"), "nbu") in rows
    mono = await src.monobank(date(2026, 12, 18))
    assert mono == [(date(2026, 12, 18), "USD", "UAH", Decimal("45.2"), "monobank")]


async def test_vnd_only_exact_dates_and_bybit_closed_days(monkeypatch):
    def handler(req):
        url = str(req.url)
        if "currency-api" in url:
            day = url.split("@")[1].split("/")[0] if "@" in url else url.split("//")[1].split(".")[0]
            shown = "2026-12-09" if day == "2026-12-10" else day  # нет публикации — отдан соседний день
            return httpx.Response(200, json={"date": shown, "usd": {"vnd": 26100}})
        return httpx.Response(200, json={"retCode": 0, "result": {"list": [
            ["1796860800000", "1", "1", "1", "90000.5", "1", "1"]]}})
    mock(monkeypatch, handler)
    vnd = await src.usd_vnd([date(2026, 12, 9), date(2026, 12, 10)])
    assert [r[0] for r in vnd] == [date(2026, 12, 9)]
    rows = await src.bybit(date(2026, 12, 10), date(2026, 12, 10), ("BTC",))
    assert rows == [(date(2026, 12, 10), "BTC", "USDT", Decimal("90000.5"), "bybit")]


async def test_backfill_fills_only_gaps_and_survives_source_failure(sqlite_db, monkeypatch):
    calls = []

    async def nbu(a, b):
        calls.append(("nbu", a, b))
        return [(a, "USD", "UAH", Decimal(40), "nbu")]

    async def bad(*a, **k):
        raise httpx.ConnectError("x")
    monkeypatch.setattr(src, "nbu", nbu)
    monkeypatch.setattr(src, "usd_vnd", bad)
    monkeypatch.setattr(src, "bybit", bad)
    report = await fx_service.backfill(date(2026, 12, 18), days=5)
    assert report["nbu"] == 1 and report["currency-api"].startswith("ошибка") and calls[0][1] == date(2026, 12, 13)
    calls.clear()
    await fx_repo.upsert([(date(2026, 12, 13) + timedelta(n), "USD", "UAH", Decimal(40), "nbu")
                          for n in range(6)])
    await fx_service.backfill(date(2026, 12, 18), days=5)
    assert calls == []


async def test_service_coverage_reads_balance_snapshots(sqlite_db, monkeypatch):
    await seed()
    await st.put("finance_balances", "UAH", {"snapshots": [{"account": "a", "day": "2026-12-10", "balance": "5"},
                                                           {"account": "a", "day": "2026-12-09", "balance": "5"}]})
    out = await fx_service.coverage(date(2026, 12, 18))
    assert out["covered"] == 1 and out["gaps"] == [{"day": "2026-12-09", "currency": "UAH"}]
