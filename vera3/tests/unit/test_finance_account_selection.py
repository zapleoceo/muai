"""Account inclusion persists independently of labels, periods and login sessions."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from console_kit import client, console_app
from dashboard.console.finance import account_identity, balances, ledger, mono_sync
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from test_finance_calendar_month import journal
from test_finance_feed import DDL

URL = "/console/api/finance"
TODAY = date(2026, 12, 31)


@pytest.mark.asyncio
async def test_imported_unanchored_and_hidden_zero_accounts_keep_selection(
    sqlite_db, monkeypatch
):
    monkeypatch.setenv("FINANCE_READ", "kv")
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    async with sqlite_db() as session:
        for statement in DDL:
            await session.execute(text(statement))
    await seed("known", "100")
    bank = account_identity.account_id("mono", "synthetic")
    zero = account_identity.legacy_id("self", "UAH", "Нулевой")
    await st.put(
        mono_sync.STORE,
        "self",
        {
            "account_owner": "self",
            "accounts": {
                "synthetic": {
                    "account": "Импортированный",
                    "currency": "UAH",
                    "ref": "fixture",
                }
            },
        },
    )
    await st.put(
        mono_sync.CACHE,
        "synthetic:2026-12",
        {"items": {"fixture": {"day": TODAY.isoformat(), "amount": "-2"}}},
    )
    await st.put(
        balances.STORE,
        "UAH",
        {
            "rev": 0,
            "excluded": [zero],
            "snapshots": [
                {"account": "Нулевой", "day": TODAY.isoformat(), "balance": "0"}
            ],
        },
    )
    async with client(console_app()) as owner:
        url = URL + "/balance/centered?currency=UAH&days=7"
        before = (await owner.get(url)).json()
        assert before["coverage"]["selected"] == 2
        assert before["actual"][-1] is None
        assert zero not in {a["id"] for a in before["accounts"]}
        assert before["selection_excluded"]["UAH"] == [zero]
        choice = {
            "month": "2026-12",
            "currency": "UAH",
            "rev": 0,
            "excluded": [bank, zero],
        }
        assert (
            await owner.post(URL + "/balances/selection", json=choice)
        ).status_code == 200
    async with client(console_app()) as owner:
        after = (await owner.get(url)).json()
        assert after["coverage"]["selected"] == 1 and after["actual"][-1] == "100"
        assert next(a for a in after["accounts"] if a["id"] == bank)["excluded"]
        assert set(after["selection_excluded"]["UAH"]) == {bank, zero}


async def seed(key: str, amount: str, name: str = "Карта") -> str:
    ident = account_identity.account_id("fixture", key)
    opening = max(Decimal(amount), Decimal(0)) + 1
    await journal(
        key,
        kind="opening",
        amount=str(opening),
        account=name,
        currency="UAH",
        day="2026-10-01",
    )
    await journal(
        key + "-payment",
        kind="expense",
        amount=str(opening - Decimal(amount)),
        account=name,
        currency="UAH",
        day=TODAY.isoformat(),
    )
    await journal(
        key + "-plan",
        kind="bill",
        amount="2",
        account=name,
        currency="UAH",
        day="2027-01-02",
    )
    for record in (key, key + "-payment", key + "-plan"):
        row = await st.require(ledger.STORE, record)
        await st.put(ledger.STORE, record, {**row, "account_id": ident})
    return ident


@pytest.mark.asyncio
async def test_selection_survives_reload_relogin_rename_and_all_off(
    sqlite_db, monkeypatch
):
    monkeypatch.setenv("FINANCE_READ", "kv")
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    first, second = await seed("first", "100"), await seed("second", "-30")
    before = await st.rows(ledger.STORE)
    async with client(console_app()) as owner:
        choice = {"month": "2026-12", "currency": "UAH", "rev": 0, "excluded": [second]}
        reply = await owner.post(URL + "/balances/selection", json=choice)
        assert reply.status_code == 200, reply.text
        assert reply.json()["currencies"]["UAH"]["totals"][-1] == "100"
        assert (await st.require(balances.STORE, "UAH"))["excluded"] == [second]
        assert (
            await owner.post(URL + "/balances/selection", json=choice)
        ).status_code == 409
    async with client(console_app()) as owner:
        for route in (
            "/balances?month=2026-10",
            "/overview",
            "/balance/centered?currency=UAH&days=7",
        ):
            reply = await owner.get(URL + route)
            assert reply.status_code == 200, reply.text
            data = reply.json()
            if route.startswith("/balance/centered"):
                assert data["actual"][-1] == "100"
                assert data["forecast"][-1]["center"] == "98"
                assert data["coverage"]["planned"] == 1
                assert {a["id"] for a in data["accounts"] if a["excluded"]} == {second}
                assert data["selection_revisions"]["UAH"] == 1
            else:
                report = data.get("balances", data)
                assert report["currencies"]["UAH"]["totals"][-1] == (
                    "101" if route.endswith("2026-10") else "100"
                )
        row = await st.require(ledger.STORE, "second")
        await st.put(ledger.STORE, "second", {**row, "account": "Новое имя"})
        row = await st.require(ledger.STORE, "second-payment")
        await st.put(ledger.STORE, "second-payment", {**row, "account": "Новое имя"})
        data = (await owner.get(URL + "/overview")).json()["balances"]["currencies"][
            "UAH"
        ]
        assert next(a for a in data["accounts"] if a["account_id"] == second)[
            "excluded"
        ]
        choice["rev"] = 1
        choice["excluded"] = [first, second]
        reply = await owner.post(URL + "/balances/selection", json=choice)
        assert reply.status_code == 200
        data = (await owner.get(URL + "/balance/centered?currency=UAH&days=7")).json()
        assert data["coverage"]["selected"] == 0 and data["actual"] == [None] * 8
        choice.update(rev=2, excluded=[])
        assert (
            await owner.post(URL + "/balances/selection", json=choice)
        ).status_code == 200
        assert (await owner.get(URL + "/overview")).json()["balances"]["currencies"][
            "UAH"
        ]["totals"][-1] == "70"
    after = await st.rows(ledger.STORE)
    assert [{**r, "account": "Карта"} for r in after] == before


@pytest.mark.asyncio
async def test_legacy_name_cannot_exclude_two_distinct_accounts(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_READ", "kv")
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    await seed("first", "100")
    await seed("second", "-30")
    async with client(console_app()) as owner:
        choice = {
            "month": "2026-12",
            "currency": "UAH",
            "rev": 0,
            "excluded": ["Карта"],
        }
        assert (
            await owner.post(URL + "/balances/selection", json=choice)
        ).status_code == 409
        assert await st.find(balances.STORE, "UAH") is None
        choice["excluded"] = ["missing"]
        assert (
            await owner.post(URL + "/balances/selection", json=choice)
        ).status_code == 409
