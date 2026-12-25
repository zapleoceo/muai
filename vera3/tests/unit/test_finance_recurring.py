"""Регулярные операции находятся сами по датам и суммам. Все имена и суммы выдуманы."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from dashboard.console.finance import recurring
from dashboard.console.finance.recurring import Move

TODAY = date(2026, 12, 25)


def moves(name, *points, direction="out", currency="USD", topic=""):
    return [Move(date.fromisoformat(day), Decimal(str(amount)), currency, direction, name, "Карта", topic) for day, amount in points]


def names(found, today=TODAY):
    return [s.last.name for s in recurring.find(found, today)]


MONTHLY = [("2026-10-05", 12), ("2026-11-04", 12), ("2026-12-05", 13)]


def test_monthly_charge_and_monthly_income_are_found_with_the_next_date():
    [series] = recurring.find(moves("Тестовый хостинг", *MONTHLY), TODAY)
    assert series.due(date(2027, 1, 1)) == date(2027, 1, 5)
    assert series.due(date(2026, 12, 1)) is None  # декабрьское уже прошло
    [income] = recurring.find(moves("ТОВ Образец", *MONTHLY, direction="in"), TODAY)
    assert income.last.direction == "in"


def test_last_day_of_a_long_month_falls_inside_a_short_one():
    [series] = recurring.find(moves("Аренда студии", ("2026-10-31", 50), ("2026-11-30", 50), ("2026-12-31", 50)), date(2027, 1, 5))
    assert series.due(date(2027, 2, 1)) == date(2027, 2, 28)


def test_two_charges_are_enough_only_when_the_name_or_the_owner_says_what_it_is():
    assert names(moves("Луна", *MONTHLY[1:])) == []
    assert names(moves("LUNA SUBSCR", *MONTHLY[1:])) == ["LUNA SUBSCR"]
    assert names(moves("Луна", *MONTHLY[1:], topic="Коммунальные")) == ["Луна"]


@pytest.mark.parametrize("points", [
    [("2026-10-05", 12), ("2026-11-04", 60), ("2026-12-05", 12)],  # суммы не похожи
    [("2026-09-01", 12), ("2026-10-20", 12), ("2026-12-15", 12)],  # не раз в месяц
    [(f"2026-{m}-{d:02}", 12) for m in ("10", "11", "12") for d in range(1, 25, 4)],  # магазин на каждый день
    [("2026-08-05", 12), ("2026-09-04", 12), ("2026-10-05", 12)],  # давно прекратилось
])
def test_everything_else_is_not_called_regular(points):
    assert names(moves("Лавка", *points)) == []


def test_an_extra_charge_in_a_month_does_not_break_the_series():
    assert names(moves("LUNA SUBSCR", *MONTHLY, ("2026-11-20", 3))) == ["LUNA SUBSCR"]


def test_codes_in_the_name_do_not_split_the_series_but_currencies_do():
    found = [*moves("LUNA* 11AA", MONTHLY[0]), *moves("LUNA* 22BB", MONTHLY[1]), *moves("LUNA* 33CC", MONTHLY[2])]
    assert names(found) == ["LUNA* 33CC"]
    found[1:2] = moves("LUNA* 22BB", MONTHLY[1], currency="EUR")
    assert names(found) == []
