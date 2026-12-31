"""Недельное окно не превращается в платёж первого дня."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal

import pytest
from dashboard.console.finance import calendar_windows


def window(amount: str = "70.00") -> dict:
    return {"key": "variable:A:food", "day": "2027-01-04", "window_start": "2027-01-04",
            "window_end": "2027-01-10", "amount": amount, "min": "35.00", "max": "90.00",
            "account_id": "A", "currency": "USD"}


@pytest.mark.parametrize("amount", ["70.00", "10.00", "0.01", "0.00", "0.00000001"])
def test_daily_parts_preserve_window_amount_and_range_exactly(amount: str) -> None:
    entry = window(amount)
    before = deepcopy(entry)
    shares = [calendar_windows.on([entry], (date(2027, 1, 4) + timedelta(days=n)).isoformat())[0] for n in range(7)]
    for field in ("amount", "min", "max"):
        assert sum(Decimal(e[field]) for e in shares) == Decimal(entry[field])
    assert len({e["key"] for e in shares}) == 7
    assert all(e["window_day"] and e["account_id"] == "A" for e in shares)
    assert entry == before
    assert calendar_windows.on([entry], "2027-01-03") == []
    assert calendar_windows.on([entry], "2027-01-11") == []


def test_first_day_is_only_one_seventh_and_each_other_day_is_present() -> None:
    entry = window()
    assert calendar_windows.on([entry], "2027-01-04")[0]["amount"] == "10.00"
    assert calendar_windows.on([entry], "2027-01-05")[0]["amount"] == "10.00"
    assert calendar_windows.on([entry], "2027-01-10")[0]["amount"] == "10.00"


def test_rounding_remainder_and_one_day_window() -> None:
    entry = window("10.00")
    assert calendar_windows.on([entry], "2027-01-04")[0]["amount"] == "1.43"
    assert calendar_windows.on([entry], "2027-01-10")[0]["amount"] == "1.42"
    entry["window_end"] = entry["window_start"]
    assert calendar_windows.on([entry], entry["day"])[0]["amount"] == "10.00"


def test_exact_plan_and_unknown_amount_keep_their_meaning() -> None:
    point = {"key": "plan:fixture", "day": "2027-01-05", "amount": "19.12345678"}
    assert calendar_windows.on([point], point["day"]) == [point]
    assert calendar_windows.on([point], "2027-01-06") == []
    unknown = {**window(), "amount": None, "min": None, "max": None}
    assert calendar_windows.on([unknown], "2027-01-05")[0]["amount"] is None


def test_equal_range_with_different_decimal_precision_stays_ordered() -> None:
    entry = {**window("0.01"), "min": "0.00000000", "max": "0.01000000"}
    for number in range(7):
        part = calendar_windows.on([entry], (date(2027, 1, 4) + timedelta(days=number)).isoformat())[0]
        assert Decimal(part["min"]) <= Decimal(part["amount"]) <= Decimal(part["max"])
