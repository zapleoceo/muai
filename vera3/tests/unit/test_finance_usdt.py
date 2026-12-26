"""USDT в журнале: запись, обмен, сводки и общий вид в USD. Все суммы синтетические."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from console_kit import client, console_app
from dashboard.console.finance import balances, balances_usd, ledger
from pydantic import ValidationError

URL = "/console/api/finance"
MONTH = "2026-01"
VIEWS = Path(__file__).parents[2] / "services/dashboard/src/dashboard/console/static/js/views"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 6))


def exchange(**extra):
    return {"kind": "transfer", "day": "2026-01-03", "amount": "100.5", "currency": "USDT", "title": "Обмен",
            "account": "Кошелёк", "target": "Карта", "target_amount": "4000", "target_currency": "UAH", "rev": 0,
            **extra}


def opening():
    return {"kind": "opening", "day": "2026-01-01", "amount": "500", "currency": "USDT", "title": "Остаток",
            "account": "Кошелёк", "rev": 0}


@pytest.mark.parametrize("code", ["USDX1", "USDTT", "BTCX", "US", "usdt"])
def test_only_three_letter_codes_and_usdt_pass(code):
    with pytest.raises(ValidationError):
        ledger.Record(**exchange(currency=code))


def test_exchange_keeps_both_amounts_and_currencies_apart():
    rows = [{"id": str(i), **ledger.Record(**item).clean()} for i, item in enumerate((opening(), exchange()))]
    summaries = ledger.dashboard(rows, MONTH)["summaries"]
    assert summaries["USDT"]["transfer"] == "100.5"
    assert summaries["USDT"]["expense"] == summaries["UAH"]["income"] == "0"
    assert Decimal(summaries["USDT"]["accounts"][0]["balance"]) == Decimal("399.5")
    assert summaries["UAH"]["accounts"] == [{"account": "Карта", "balance": "4000"}]
    chart = balances.timeline(rows, [], MONTH)["currencies"]
    assert Decimal(chart["USDT"]["totals"][-1]) == Decimal("399.5")


@pytest.mark.asyncio
async def test_journal_api_saves_exchange_and_overview_converts_it(sqlite_db):
    async with client(console_app()) as c:
        for key, item in (("11111111-1111-4111-8111-111111111111", opening()),
                          ("22222222-2222-4222-8222-222222222222", exchange())):
            res = await c.post(f"{URL}/{key}", json=item)
            assert res.status_code == 200, res.text
    from dashboard.console.studio_team import finance_read as fr

    rows = await fr.rows(ledger.STORE)
    report = balances.timeline(rows, [], MONTH)
    usd = await balances_usd.build(report)
    assert usd["rates"]["USDT"]["approximate"] is True
    assert "USDT" not in [gap["currency"] for gap in usd["gaps"]]


@pytest.mark.parametrize("view", ["finance-entry.js", "finance-balances.js"])
def test_currency_fields_accept_usdt(view):
    kit = (VIEWS / "finance-chart-kit.js").read_text(encoding="utf-8")
    size, pattern = re.search(r'CURRENCY_FIELD = \{maxLength:(\d), pattern:"([^"]+)"\}', kit).groups()
    assert int(size) == 4
    assert all(re.fullmatch(pattern, code) for code in ("USD", "usd", "USDT", "usdt"))
    assert not any(re.fullmatch(pattern, code) for code in ("US", "USDX", "USDTT"))
    source = (VIEWS / view).read_text(encoding="utf-8")
    assert "CURRENCY_FIELD" in source and "maxLength:3" not in source
