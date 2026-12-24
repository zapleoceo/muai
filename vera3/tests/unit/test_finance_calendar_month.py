"""Месяц календаря: факт, «На разбор» и прогноз не смешиваются, чтение ничего не пишет. Данные выдуманы."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from console_kit import client, console_app
from dashboard.console.finance import calendar_facts, ledger, scope
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from test_finance import URL, entry
from test_finance_feed import DDL
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

pytestmark = pytest.mark.asyncio
TODAY = date(2026, 12, 20)


@pytest.fixture(autouse=True)
def _day(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(ledger, "today", lambda: TODAY)


async def journal(key, **fields):
    record = ledger.Record(**{**entry(day="2026-12-10", payer="self", account_owner="self"), **fields})
    await st.edit(ledger.STORE, key, 0, {**record.clean(), "source": "Fixture"})


async def month(value="2026-12"):
    async with client(console_app()) as c:
        reply = await c.get(URL + "/calendar/month", params={"month": value})
        assert reply.status_code == 200, reply.text
        return reply.json()


async def dump():
    async with get_session() as s:
        return [tuple(r) for r in await s.execute(text("SELECT kind, id, body FROM console_studio_items ORDER BY kind, id"))]


def on(data, day):
    return next(d for d in data["days"] if d["day"] == day)


async def test_empty_month_is_a_full_grid_without_guesses(sqlite_db):
    data = await month("2026-02")
    assert len(data["days"]) == 28 and data["rows"] == data["expected"] == []
    assert data["totals"]["fact"]["out"] == {"by": {}, "usd": None, "unpriced": []}


async def test_facts_review_and_forecast_stay_apart_and_nothing_is_written(sqlite_db):
    for n, day in enumerate(("2026-10-22", "2026-11-22")):
        await journal(f"host-{n}", kind="expense", title="Тестовый хостинг", amount="10", day=day)
    await journal("spent", kind="expense", title="Обед", amount="4")
    await journal("got", kind="income", title="Продажа", amount="9")
    await journal("other", kind="expense", title="Чужое", amount="70", payer="other")
    async with get_session() as db:
        db.add(EventRow(source="gmail", project="personal", account="fixture", source_event_id="m1", triage_status="done",
                        occurred_at=datetime(2026, 12, 10, 3), content_text="Transaction 55 USD"))
    before = await dump()
    data = await month()
    day = on(data, "2026-12-10")
    assert (day["fact"]["out"]["by"], day["fact"]["in"]["by"], day["review"]) == ({"USD": "4"}, {"USD": "9"}, 1)
    assert day["fact"]["out"]["usd"] == "4.00"
    assert {r["title"]: r["state"] for r in data["rows"] if r["id"] in ("spent", "other")} == {"Обед": "fact", "Чужое": "other"}
    [host] = [e for e in data["expected"] if e["day"] == "2026-12-22"]
    assert (host["title"], host["amount"], host["estimate"], host["status"]) == ("Тестовый хостинг", "10", True, "expected")
    assert "списаний примерно раз в месяц подряд 2" in host["basis"] and "22.11.2026" in host["basis"]
    assert on(data, "2026-12-22")["fact"]["out"]["by"] == {}
    assert data["totals"]["expected"]["out"]["by"] == {"USD": "10"}
    assert data["totals"]["fact"]["out"]["by"] == {"USD": "4"} and data["totals"]["review"]["count"] == 1
    assert await dump() == before


async def test_own_plan_replaces_the_forecast_and_an_old_debt_is_overdue(sqlite_db):
    for n, day in enumerate(("2026-10-22", "2026-11-22")):
        await journal(f"host-{n}", kind="expense", title="Тестовый хостинг", amount="10", day=day)
    await journal("plan", kind="bill", title="Тестовый хостинг", amount="11", day="2026-12-23")
    await journal("debt", kind="receivable", title="Долг друга", amount="30", day="2026-11-01")
    data = await month()
    here = [e for e in data["expected"] if e["day"] < "2027"]
    assert [(e["title"], e["status"], e["direction"]) for e in here] == [
        ("Долг друга", "overdue", "in"), ("Тестовый хостинг", "expected", "out")]
    assert here[1]["amount"] == "11" and here[1]["record"]["id"] == "plan"
    january = await month("2027-01")
    assert [(e["title"], e["day"]) for e in january["expected"]] == [("Зарплата", "2027-01-10"), ("Тестовый хостинг", "2027-01-22")]
    assert "прошлых поступлений не найдено" in january["expected"][0]["basis"]  # просроченное живёт в текущем месяце


async def paid(category="Зарплата", **fields):
    for n, day in enumerate(("2026-10-10", "2026-11-10", "2026-12-10")):
        await journal(f"pay-{n}", **{"kind": "income", "title": "ACME", "amount": "1000", "day": day, "category": category, **fields})


async def test_salary_is_expected_once(sqlite_db):
    await paid()
    data = await month("2027-01")
    assert [(e["title"], e["kind"], e["amount"]) for e in data["expected"]] == [("ACME", "Зарплата", "1000")]
    assert data["totals"]["expected"]["in"]["by"] == {"USD": "1000"}


@pytest.mark.parametrize("title", ["Зарплата ACME", "ACME", "Зарплата", "Заработная плата ACME"])
async def test_own_salary_plan_replaces_the_forecast(sqlite_db, title):
    await paid()
    await journal("plan", kind="receivable", title=title, amount="1100", day="2027-01-12")
    data = await month("2027-01")
    assert [(e["title"], e["amount"]) for e in data["expected"]] == [(title, "1100")]
    assert data["totals"]["expected"]["in"]["by"] == {"USD": "1100"}


async def test_plan_of_another_payer_or_a_payment_keeps_the_salary_forecast(sqlite_db):
    await paid()
    await journal("other", kind="receivable", title="Зарплата Луна", amount="5", day="2027-01-12")
    await journal("nanny", kind="bill", title="Зарплата", amount="7", day="2027-01-12")
    totals = (await month("2027-01"))["totals"]["expected"]
    assert totals["in"]["by"] == {"USD": "1005"} and totals["out"]["by"] == {"USD": "7"}


async def test_transfer_to_self_without_its_other_side_is_not_a_regular_payment(sqlite_db):
    await paid(kind="expense", category="Перевод между своими счетами")
    assert [e["kind"] for e in (await month("2027-01"))["expected"]] == ["Зарплата"]  # только срок без суммы


async def test_unknown_rate_keeps_the_exact_sum(sqlite_db):
    await journal("spent", kind="expense", currency="VND", amount="50000")
    day = on(await month(), "2026-12-10")
    assert day["fact"]["out"] == {"by": {"VND": "50000"}, "usd": None, "unpriced": ["VND"]}


async def test_feed_names_the_statement_row_and_adds_the_missing_one(sqlite_db, monkeypatch):
    from dashboard.console.finance import mono_sync

    async def refs():
        return {"mono:k1"}

    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await st.put(mono_sync.STORE, "self", {"since": 1, "accounts": {"k1": {"account": "Карта", "currency": "UAH", "cursor": 0}}})
    await st.put(mono_sync.CACHE, "k1:2026-12", {"items": {"s1": {"day": "2026-12-10", "amount": "-25", "at": 1765335600}}})
    async with sqlite_db() as s:
        for ddl in DDL:
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Карта','UAH','mono:k1')"))
        for n, key, who in ((1, "mono:s1", "Кафе Луна"), (2, "mono:gone", "Лавка")):
            await s.execute(text("INSERT INTO fin_transactions (id, account_id, op_type, at, day, external_hash, amount, currency,"
                                 " counterparty_raw) VALUES (:n,1,'statement','2026-12-10 03:00:00','2026-12-10',:k,-25,'UAH',:w)"),
                            {"n": n, "k": key, "w": who})
    async with client(console_app()) as c:
        items = (await c.get(URL + "/overview")).json()["items"]
    assert sorted((r["title"], r["origin"]) for r in items) == [("Кафе Луна", "statement"), ("Лавка", "feed")]
    assert all(len(r["txs"]) == 1 and "keys" not in r for r in items)
    assert len({r["account_id"] for r in items}) == 1  # один счёт в отборе
    day = on(await month(), "2026-12-10")
    assert day["fact"]["out"]["by"] == {"UAH": "25"}  # строка только из ленты в суммы не входит


@pytest.mark.parametrize("value", ["2026-12", "2026-09"])
async def test_day_sums_match_the_listed_rows_beyond_one_history_page(sqlite_db, value):
    async with st.atomic():
        for n in range(620):
            await journal(f"n{n}", kind="expense", title=f"Покупка {n}", amount="1", day=f"2026-12-{n % 20 + 1:02}")
        for n in range(3):
            await journal(f"old{n}", kind="income", title=f"Давняя {n}", amount="5", day="2026-09-07")
    data = await month(value)
    assert len(data["rows"]) == (620 if value == "2026-12" else 3)
    for day in data["days"]:
        listed = [r for r in data["rows"] if r["movement_day"] == day["day"]]
        assert day["count"] == len(listed)
        for side, kind in (("out", "expense"), ("in", "income")):
            total = sum(Decimal(r["amount"]) for r in listed if r["state"] == "fact" and r["kind"] == kind)
            assert Decimal(day["fact"][side]["by"].get("USD", "0")) == total


async def test_only_confirmed_personal_movements_are_counted():
    def op(kind, amount, origin="ledger", **kw):
        return {"id": f"{origin}-{kind}-{amount}", "movement_day": "2026-12-10", "kind": kind, "amount": amount,
                "currency": kw.pop("currency", "USD"), "origin": origin, **kw}

    counted = [op("income", "100"), op("expense", "30"), op("bill", "20", settled="2026-12-10"), op("income", "50000", currency="VND"),
               op("expense", "2.50", "statement", status="bank", account_owner="self")]
    shown = [op("income", "5", "statement", status="hold"), op("expense", "7", "statement", status="transfer_hint"),
             op("expense", "9", "statement", status="bank", outside_owner=True, account_owner="other"),
             op("expense", "11", "candidate"), op("deposit_charge", "13", "deposit"), op("transfer", "17"),
             op("income", "40", payer="other"), op("expense", "3", "feed")]
    rows = calendar_facts.month_rows([*counted, *shown, {**op("income", "1"), "movement_day": "2027-01-01"}], [], "2026-12")
    assert len(rows) == len(counted) + len(shown)
    assert calendar_facts.totals(rows, "fact") == {"in": {"USD": 100, "VND": 50000}, "out": {"USD": Decimal("52.50")}}
