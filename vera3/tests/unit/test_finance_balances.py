"""Daily balances use synthetic personal accounts only."""
from datetime import date

import pytest
from console_kit import client, console_app
from dashboard.console.finance import balances, ledger

URL = "/console/api/finance/balances"
MONTH = "2026-01"


def item(kind, day, amount, account="Карта", **kw):
    return {"kind": kind, "day": day, "amount": amount, "currency": "USD", "account": account, **kw}


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 5))


def test_daily_balance_is_not_turnover():
    rows = [
        item("opening", "2025-12-01", "100"),
        item("expense", "2025-12-31", "10", "карта"),
        item("income", "2026-01-01", "5"),
        item("expense", "2026-01-02", "100"),
        item("refund", "2026-01-03", "1.21"),
        item("bill", "2026-01-01", "3", settled="2026-01-03"),
        item("bill", "2025-12-01", "1", repeat="monthly", payments={"2025-12": "2026-01-04"}),
        item("bill", "2026-01-02", "500"),
        item("income", "2026-01-02", "500", reopened=True),
        item("expense", "2026-01-02", "500", archived=True),
        item("income", "2026-01-02", "500", payer="other"),
        item("income", "2026-01-02", "500", account_owner="other"),
        item("income", "2026-01-02", "500", account_owner="unknown"),
        item("income", "2026-01-06", "500"),
        item("budget", "2026-01-01", "500"),
    ]
    result = balances.timeline(rows[::-1], [], MONTH)
    assert result["days"] == [f"2026-01-0{i}" for i in range(1, 6)]
    usd = result["currencies"]["USD"]
    assert len(usd["accounts"]) == 1
    assert usd["totals"] == ["95", "-5", "-6.79", "-7.79", "-7.79"]
    assert not balances.timeline(rows, [], "2026-02")["days"]


def test_cross_currency_transfer_and_partial_history():
    rows = [
        item("opening", "2026-01-01", "100"),
        item("opening", "2026-01-02", "1", "Банк", currency="VND"),
        item("transfer", "2026-01-03", "2", target="Банк", target_currency="VND", target_amount="50000"),
        item("expense", "2026-01-03", "4", "Второй"),
    ]
    group = balances.timeline(rows, [], MONTH)["currencies"]
    assert group["VND"]["totals"] == [None, "1", "50001", "50001", "50001"]
    assert group["USD"]["totals"] == [None] * 5
    cfg = [{"id": "USD", "excluded": ["второй"]}]
    assert balances.timeline(rows, cfg, MONTH)["currencies"]["USD"]["totals"] == ["100", "100", "98", "98", "98"]


def test_snapshot_closes_day_after_all_postings():
    rows = [item("income", "2026-01-02", "80"), item("expense", "2026-01-03", "5")]
    cfg = [{"id": "USD", "snapshots": [{"day": "2026-01-02", "account": "Карта", "balance": "20"}]}]
    data = balances.timeline(rows, cfg, MONTH)["currencies"]["USD"]
    assert data["totals"] == [None, "20", "15", "15", "15"]
    assert data["accounts"][0]["anchors"] == ["2026-01-02"]


@pytest.mark.asyncio
async def test_persistent_selection_signed_snapshot_and_access(sqlite_db):
    app = console_app()
    point = {"month": MONTH, "day": "2026-01-02", "account": "Карта", "currency": "USD", "rev": 0, "balance": "-5"}
    url = URL + "/snapshot"
    select = URL + "/selection"
    async with client(app, signed_in=False) as c:
        assert (await c.get(URL)).status_code == 401
        assert (await c.post(url, json=point)).status_code == 401
    async with client(app) as c:
        assert (await c.post(url, json=point, headers={"origin": "https://bad.invalid"})).status_code == 403
        assert (await c.post(url, json={**point, "day": "2026-01-06"})).status_code == 422
        assert (await c.post(url, json={**point, "day": "2025-12-20"})).status_code == 422
        assert (await c.get(URL + "?month=2026-13")).status_code == 422
        data = (await c.post(url, json=point)).json()
        assert data["currencies"]["USD"]["totals"] == [None, "-5", "-5", "-5", "-5"]
        assert (await c.post(url, json=point)).status_code == 409
        assert (await c.post(url, json={**point, "currency": "EUR"})).status_code == 200
        reply = await c.post(url, json={**point, "account": "Сбережения", "balance": "0", "rev": 1})
        assert reply.json()["currencies"]["USD"]["rev"] == 2
        selection = {"month": MONTH, "currency": "USD", "rev": 2, "excluded": ["Карта"]}
        assert (await c.post(select, json={**selection, "excluded": ["missing"]})).status_code == 409
        assert (await c.post(select, json=selection)).status_code == 200
        assert (await c.post(select, json=selection)).status_code == 409
        groups = (await c.get(URL + "?month=" + MONTH)).json()["currencies"]
        assert groups["USD"]["totals"] == [None, "0", "0", "0", "0"]
        assert groups["EUR"]["totals"][-1] == "-5"
        assert groups["USD"]["accounts"][0]["excluded"]
        reply = await c.post(select, json={**selection, "rev": 3, "excluded": ["Карта", "Сбережения"]})
        assert reply.json()["currencies"]["USD"]["totals"] == [None] * 5
        reply = await c.post(url, json={**point, "rev": 4, "balance": "-12.03"})
        assert reply.json()["currencies"]["USD"]["accounts"][0]["values"][-1] == "-12.03"
        assert (await c.get("/console/api/finance?month=" + MONTH)).json()["items"] == []
