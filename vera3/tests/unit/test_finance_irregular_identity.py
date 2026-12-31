"""Регрессии ревью: одинаковые названия счетов и независимые операции одной суммы."""
from __future__ import annotations

from decimal import Decimal

import pytest
from dashboard.console.finance import irregular
from dashboard.console.finance.recurring import Link
from test_finance_irregular import TODAY, history


def forecast(rows: list[dict], expected: list[dict] | None = None, paid: dict[int, Link] | None = None) -> list[dict]:
    return irregular.read(rows, expected or [], "2027-01", TODAY, paid=paid)


def test_same_display_name_keeps_two_account_ids_and_keys_separate() -> None:
    a = [{**r, "account_id": "A"} for r in history()]
    b = [{**r, "id": "b-" + r["id"], "account_id": "B", "amount": "140"} for r in history()]
    result = forecast(a + b)
    totals = {ident: sum(Decimal(e["amount"]) for e in result if e.get("account_id") == ident) for ident in ("A", "B")}
    assert totals == {"A": Decimal(310), "B": Decimal(620)}
    assert len({e["key"] for e in result}) == len(result) == 10


@pytest.mark.parametrize("category", ["Продукты", "Другое"])
def test_merchant_plan_on_b_cannot_hide_spending_on_a(category: str) -> None:
    rows = [{**r, "title": "Поставщик", "account_id": "A"} for r in history()]
    plan = {"day": "2027-01-15", "direction": "out", "currency": "USD", "outside": False,
            "unconfirmed": False, "title": "Поставщик", "account_id": "B", "account": "Карта",
            "record": {"account_id": "B", "account": "Карта", "category": category}}
    assert sum(Decimal(e["amount"]) for e in forecast(rows, [plan])) == Decimal(310)
    plan["account_id"] = plan["record"]["account_id"] = "A"
    assert forecast(rows, [plan]) == []


def test_subscription_on_b_does_not_remove_same_merchant_from_a() -> None:
    a = [{**r, "title": "Поставщик", "account_id": "A"} for r in history()]
    b = [{**a[0], "id": "subscription-" + day, "account_id": "B", "category": "Подписки",
          "movement_day": day, "title": "Поставщик", "amount": "70"}
         for day in ("2026-10-05", "2026-11-05", "2026-12-05")]
    ranks = irregular._series(a + b, {}, TODAY)
    assert len(ranks["id:B"]) == 1 and ranks["id:A"] == []
    assert irregular._regular(b[0], ranks) and not irregular._regular(a[0], ranks)
    result = forecast(a + b)
    assert result and {e.get("account_id") for e in result} == {"A"}
    assert sum(Decimal(e["amount"]) for e in result) == Decimal(310)


@pytest.mark.parametrize("linked_tx,excluded", [(700, False), (701, True)])
def test_only_the_linked_transaction_is_excluded(linked_tx: int, excluded: bool) -> None:
    rows = [{**r, "account_id": "A"} for r in history()[::2]]
    def tx(ident: int) -> dict:
        return {"id": ident, "counterparty": "Лавка", "description": "", "explanation": ""}
    rows[0]["txs"] = [tx(701)]
    incoming = {**rows[0], "id": "repayment", "kind": "income", "txs": [tx(700)]}
    before = [dict(r) for r in rows]
    result = forecast([*rows, incoming], paid={linked_tx: Link("owed:fixture")})
    whole = sum(Decimal(e["amount"]) for e in forecast(rows))
    total = sum(Decimal(e["amount"]) for e in result)
    assert (total < whole) if excluded else (total == whole)
    assert rows == before


def test_a_legacy_plan_cannot_guess_an_identified_account() -> None:
    rows = [{**r, "account_id": "A"} for r in history()]
    plan = {"day": "2027-01-15", "direction": "out", "currency": "USD", "outside": False,
            "unconfirmed": False, "title": rows[0]["title"],
            "record": {"account": "Карта", "category": "Продукты"}}
    assert sum(Decimal(e["amount"]) for e in forecast(rows, [plan])) == Decimal(310)


def test_coverage_is_separate_and_account_renaming_does_not_split_identity() -> None:
    a = [{**r, "id": "a-" + r["id"], "account_id": "A"} for r in history(4)]
    b = [{**r, "account_id": "B"} for r in history()]
    assert {e["account_id"] for e in forecast(a + b)} == {"B"}
    for row in b[:7]:
        row["account"] = "Новое имя"
    result = forecast(b)
    assert {e["account_id"] for e in result} == {"B"}
    assert len(result) == 5 and sum(Decimal(e["amount"]) for e in result) == Decimal(310)
