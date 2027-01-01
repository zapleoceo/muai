"""Синтетические категории: прогноз не меняет историю и не создаёт операции."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal

import pytest
from dashboard.console.finance import irregular
from dashboard.console.finance.recurring import Link

TODAY = date(2026, 12, 31)
MONDAY = date(2026, 12, 28)


def history(weeks: int = 14) -> list[dict]:
    return [{"id": str(n), "origin": "ledger", "kind": "expense", "title": f"Лавка {chr(1040 + n)}",
             "account": "Карта", "currency": "USD", "category": "Продукты", "amount": "70",
             "movement_day": (MONDAY - timedelta(weeks=n, days=-2)).isoformat()}
            for n in range(1, weeks + 1)]


def forecast(rows: list[dict], expected: list[dict] | None = None, month: str = "2027-01") -> list[dict]:
    return irregular.read(rows, expected or [], month, TODAY)


def test_weekly_windows_reconcile_with_month_without_mutation() -> None:
    rows = history()
    before = deepcopy(rows)
    result = forecast(rows)
    assert rows == before
    assert len(result) == 5
    assert result[0]["window_start"] == "2027-01-01"
    assert result[0]["window_end"] == "2027-01-03"
    assert result[-1]["window_end"] == "2027-01-31"
    assert sum(Decimal(e["amount"]) for e in result) == Decimal(310)
    assert all(e["min"] == e["max"] == e["amount"] and e["estimate"] for e in result)
    assert all(e["classification"] == "irregular" and e["sample_weeks"] == 13 for e in result)
    assert forecast(rows, month="2026-11") == []
    assert forecast(rows, month="2026-12") == []


def test_current_month_starts_after_today_and_clips_week() -> None:
    today = date(2026, 12, 29)
    rows = history()
    result = irregular.read(rows, [], "2026-12", today)
    assert [(e["window_start"], e["window_end"], e["amount"]) for e in result] == [
        ("2026-12-30", "2026-12-31", "20.00")]


def test_single_large_purchase_is_excluded_from_the_weekly_baseline() -> None:
    rows = history()
    rows.append({**rows[0], "id": "one-off", "amount": "10000"})
    result = forecast(rows)
    assert sum(Decimal(e["amount"]) for e in result) == Decimal(310)
    assert all(e["excluded_outliers"] == 1 for e in result)


def test_zero_weeks_contribute_to_median_and_range() -> None:
    rows = history()
    rows = [r for n, r in enumerate(rows) if n % 2 == 0]
    result = forecast(rows)
    assert result
    assert all(Decimal(e["min"]) == 0 for e in result)
    assert Decimal(150) < sum(Decimal(e["amount"]) for e in result) < Decimal(175)
    assert sum(Decimal(e["max"]) for e in result) == Decimal(310)


@pytest.mark.parametrize("fields", [
    {"kind": "transfer"}, {"kind": "payable"}, {"kind": "refund"},
    {"account": ""}, {"payer": "other"}, {"account_owner": "other"},
    {"outside_owner": True}, {"copy": True}, {"origin": "candidate", "confirmed": False},
    {"review": "pending"}, {"classification": "hold"},
    {"status": "own_transfer"}, {"repeat": "monthly"},
])
def test_ineligible_history_does_not_make_a_forecast(fields: dict) -> None:
    assert forecast([{**r, **fields} for r in history()]) == []


def test_short_or_rare_history_is_unknown() -> None:
    assert forecast(history(4)) == []
    assert forecast(history(14)[::5]) == []


def test_accounts_and_currencies_do_not_get_mixed() -> None:
    rows = history()
    rows += [{**r, "id": "eur-" + r["id"], "currency": "EUR", "amount": "140"} for r in history()]
    rows += [{**r, "id": "cash-" + r["id"], "account": "Наличные", "amount": "35"} for r in history()]
    result = forecast(rows)
    totals = {}
    for e in result:
        key = e["account"], e["currency"]
        totals[key] = totals.get(key, Decimal(0)) + Decimal(e["amount"])
    assert totals == {("Карта", "USD"): Decimal(310), ("Карта", "EUR"): Decimal(620),
                      ("Наличные", "USD"): Decimal(155)}


def test_already_planned_category_and_recurring_series_are_excluded() -> None:
    rows = history()
    plan = {"day": "2027-01-15", "direction": "out", "currency": "USD", "outside": False, "unconfirmed": False,
            "title": "Покупки", "record": {"account": "Карта", "category": "Продукты"}}
    assert forecast(rows, [plan]) == []
    plan["day"] = "2027-02-15"
    assert forecast(rows, [plan])
    plan["day"] = "2027-01-15"
    plan["outside"] = True
    assert forecast(rows, [plan])
    rows = [{**r, "title": "Тестовая подписка", "category": "Подписки", "movement_day": day}
            for r, day in zip(history()[:3], ["2026-10-05", "2026-11-05", "2026-12-05"], strict=True)]
    rows += [{**r, "kind": "income", "category": "Зарплата"} for r in history()]
    assert forecast(rows) == []


def test_linked_obligation_payments_are_excluded() -> None:
    rows = history()
    paid = {}
    for ident, row in enumerate(rows, start=700):
        row["txs"] = [{"id": ident, "counterparty": row["title"], "description": "", "explanation": ""}]
        paid[ident] = Link("owed:fixture")
    assert irregular.read(rows, [], "2027-01", TODAY, paid=paid) == []


def test_uncategorised_spending_counts_and_an_uncategorised_plan_does_not_hide_it() -> None:
    rows = [{**r, "category": ""} for r in history()]
    plan = {"day": "2027-01-15", "direction": "out", "currency": "USD", "outside": False, "unconfirmed": False,
            "title": "Другой платёж", "record": {"account": "Карта", "category": ""}}
    result = forecast(rows, [plan])
    assert {e["title"] for e in result} == {irregular.UNNAMED}
    assert sum(Decimal(e["amount"]) for e in result) == Decimal(310)


def test_last_week_is_compared_with_the_weeks_before_it() -> None:
    rows = history()
    rows[0]["amount"] = "700"  # the checked week must not raise its own norm
    rows.append({**rows[0], "id": "plan", "repeat": "monthly", "amount": "5000"})
    start, ((usual, spent),) = irregular.last_week(rows, TODAY)
    assert start == MONDAY - timedelta(weeks=1)
    assert (round(usual["center"], 2), [r["amount"] for r in spent]) == (Decimal(70), ["700"])
