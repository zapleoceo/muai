"""Чистые функции сравнения: операция с платежом плана (подходит не ровно один — None) и похожие операции."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from vera_shared.finance.explain_questions import SHOP
from vera_shared.finance.recipient_name import seller

from dashboard.console.financier.suggestions import fingerprint

WINDOW = timedelta(days=7)
ESTIMATE_TOLERANCE = Decimal("0.15")


def direction(amount: Decimal) -> str:
    return "owed_to_me" if amount > 0 else "i_owe"


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value) if isinstance(value, str) and value else None


def _amount_fits(paid: Decimal, item: Mapping[str, Any]) -> bool:
    if item.get("amount") is None:
        return False
    want = Decimal(str(item["amount"]))
    if item.get("amount_is_estimate"):
        return abs(paid - want) <= want * ESTIMATE_TOLERANCE
    return paid == want


def _date_fits(day: date, item: Mapping[str, Any]) -> bool:
    due = _day(item.get("due_on"))
    if due is not None:
        return abs(day - due) <= WINDOW
    latest = _day(item.get("due_latest"))
    return latest is not None and day <= latest + WINDOW


def plan_item_for(tx: Mapping[str, Any], items: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    amount = Decimal(str(tx["amount"]))
    day = _day(tx.get("day")) or _day(tx.get("at"))
    if amount == 0 or day is None:
        return None
    currency = (tx.get("currency") or "").upper()
    found = [i for i in items
             if i.get("direction") == direction(amount) and (i.get("currency") or "").upper() == currency
             and _amount_fits(abs(amount), i) and _date_fits(day, i)]
    return found[0] if len(found) == 1 else None


def group_of(tx: Mapping[str, Any]) -> str | None:
    """Похожие — тот же продавец без номера заказа (`seller`), валюта и направление. Без контрагента группы нет."""
    name = seller(tx.get("counterparty_raw"))
    if not name:
        return None
    side = "in" if float(tx["amount"]) > 0 else "out"
    return f"group:{fingerprint(name, side, (tx.get('currency') or '').upper())}"


def account_group(tx: Mapping[str, Any]) -> str | None:
    """Похожие в пределах одного счёта и вида операции: ответ владельца, как и правило из него, на другие не переходит.

    У покупок по карте ключ прежний, без вида: по нему записаны разобранные группы и отказы."""
    group, kind = group_of(tx), tx["op_type"]
    return group and f"{group}@{tx['account_id']}{'' if kind == SHOP else f'#{kind}'}"
