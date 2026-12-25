"""Одни деньги и в выписке, и в журнале: факт — строка выписки, запись журнала только закрывает план. Ничего не пишет."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from dashboard.console.finance import calendar_links

NEAR = 3  # дней между записью журнала и операцией выписки
SAME, MAYBE = "same", "maybe"
_IN, _OUT = ("income", "refund", "receivable"), ("expense", "bill", "payable")


def _personal(row: dict[str, Any]) -> bool:
    return all(row.get(who) in (None, "self") for who in ("payer", "account_owner")) and not row.get("outside_owner")


def _alike(record: dict[str, Any], tx: dict[str, Any]) -> bool:
    return (record["currency"] == tx["currency"] and Decimal(record["amount"]) == Decimal(tx["amount"])
            and (record["kind"] in _IN) == (tx["kind"] in _IN) and _apart(record, tx) <= NEAR)


def _apart(record: dict[str, Any], tx: dict[str, Any]) -> int:
    return abs((date.fromisoformat(record["movement_day"]) - date.fromisoformat(tx["movement_day"])).days)


def _sure(record: dict[str, Any], tx: dict[str, Any]) -> bool:
    """Плательщик назван и там, и там, а счёт в записи не указан или тот же."""
    known = next(iter(tx.get("txs", [])), {})
    ours, theirs = (set(calendar_links.payer(name or "").split()) for name in
                    (record["title"], known.get("counterparty") or known.get("description")))
    account = (record.get("account") or "").casefold()
    return bool(ours and theirs) and (ours <= theirs or theirs <= ours) and account in ("", tx["account"].casefold())


def mark(operations: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """Ставит записям журнала `twin`: `same` — в суммы не входит, `maybe` — входит, но сомнение видно в строке.

    Возвращает день банка для записей `same`: (id, день записи) → день операции выписки. По нему движение ставит график."""
    bank = [r for r in operations if r["origin"] == "statement" and r["status"] == "bank" and _personal(r)]
    book = [r for r in operations if r["origin"] == "ledger" and r["kind"] in (*_IN, *_OUT)
            and not r.get("statement_verified") and _personal(r)]
    pairs = [(record, tx) for record in book for tx in bank if _alike(record, tx)]
    used: set[str] = set()
    days: dict[tuple[str, str], str] = {}
    for record, tx in sorted((p for p in pairs if _sure(*p)), key=lambda p: _apart(*p)):
        if "twin" not in record and tx["id"] not in used:
            record["twin"] = SAME
            used.add(tx["id"])
            days[record["id"], record["movement_day"]] = tx["movement_day"]
    for record, tx in pairs:
        if tx["id"] not in used:
            record.setdefault("twin", MAYBE)
    return days
