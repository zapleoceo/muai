"""Записи журнала, похожие на операцию выписки. Сходство — не доказательство: сумма остаётся, сомнение видно в строке."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

NEAR = 3  # дней между записью журнала и операцией выписки
MAYBE = "maybe"
_IN, _OUT = ("income", "refund", "receivable"), ("expense", "bill", "payable")


def _personal(row: dict[str, Any]) -> bool:
    return all(row.get(who) in (None, "self") for who in ("payer", "account_owner")) and not row.get("outside_owner")


def _alike(record: dict[str, Any], tx: dict[str, Any]) -> bool:
    apart = date.fromisoformat(record["movement_day"]) - date.fromisoformat(tx["movement_day"])
    return (record["currency"] == tx["currency"] and Decimal(record["amount"]) == Decimal(tx["amount"])
            and (record["kind"] in _IN) == (tx["kind"] in _IN) and abs(apart.days) <= NEAR)


def mark(operations: list[dict[str, Any]]) -> None:
    """Ставит `twin: maybe` обеим строкам: и записи журнала, и операции выписки. Доказанную пару (`proof`) раньше сводит `overview.matches_statement`."""
    bank = [r for r in operations if r["origin"] == "statement" and r["status"] == "bank" and _personal(r)]
    book = [r for r in operations if r["origin"] == "ledger" and r["kind"] in (*_IN, *_OUT)
            and not r.get("statement_verified") and not r.get("copy") and _personal(r)]
    for record in book:
        for tx in bank:
            if _alike(record, tx):
                record["twin"] = tx["twin"] = MAYBE
