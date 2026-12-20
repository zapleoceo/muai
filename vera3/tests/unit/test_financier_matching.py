"""F8: сверка операции с платежом плана — только однозначное совпадение."""
from datetime import date, datetime
from decimal import Decimal

from dashboard.console.financier.matching import direction, plan_item_for

TX = {"id": 1, "amount": Decimal("500"), "currency": "usd", "at": datetime(2026, 12, 19, 10), "day": None}
ITEM = {"id": 31, "direction": "owed_to_me", "currency": "USD", "amount": Decimal("500"),
        "amount_is_estimate": False, "due_on": date(2026, 12, 15), "due_latest": None}


def test_exact_amount_currency_direction_and_window():
    assert plan_item_for(TX, [ITEM])["id"] == 31
    assert plan_item_for({**TX, "day": "2026-12-19"}, [ITEM])["id"] == 31
    assert direction(Decimal("-1")) == "i_owe"


def test_no_guessing():
    assert plan_item_for(TX, [ITEM, {**ITEM, "id": 32}]) is None  # двое подходят — не выбираем
    assert plan_item_for({**TX, "amount": Decimal("-500")}, [ITEM]) is None  # не то направление
    assert plan_item_for({**TX, "amount": Decimal("0")}, [ITEM]) is None
    assert plan_item_for({**TX, "at": None}, [ITEM]) is None
    assert plan_item_for(TX, [{**ITEM, "due_on": date(2026, 11, 1)}]) is None  # вне окна
    assert plan_item_for(TX, [{**ITEM, "amount": None}]) is None


def test_estimate_and_floating_due():
    estimate = {**ITEM, "amount": Decimal("540"), "amount_is_estimate": True}
    assert plan_item_for(TX, [estimate])["id"] == 31
    assert plan_item_for(TX, [{**estimate, "amount": Decimal("700")}]) is None
    floating = {**ITEM, "due_on": None, "due_latest": date(2026, 12, 31)}
    assert plan_item_for(TX, [floating])["id"] == 31
    assert plan_item_for(TX, [{**floating, "due_latest": date(2026, 12, 1)}]) is None
    assert plan_item_for(TX, [{**floating, "due_latest": None}]) is None
