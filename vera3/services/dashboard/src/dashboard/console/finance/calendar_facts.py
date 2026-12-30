"""Операции месяца по дням: проведённое, ждущее в «На разбор» и справочное. Ничего не пишет."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from dashboard.console.finance import (
    ledger,
    own_transfers,
    poster_rows,
    review_queue,
    same_purchase,
)
from dashboard.console.finance.recurring import Link, Move

IN, OUT = ("income", "refund", "receivable"), ("expense", "bill", "payable")
FACT, REVIEW, OTHER = "fact", "review", "other"
Sums = dict[str, dict[str, Decimal]]
# Перевод себе, у которого вторая сторона не нашлась: узнаётся по словам владельца, а не по имени получателя.
_TO_SELF = re.compile(r"(?:между|між)\s+сво|(?:перевод|переказ)\w*\s+(?:самому\s+)?(?:себе|собі)|на\s+сво[йюї]\w*\s+(?:сч[её]т|рахун|карт)",
                      re.IGNORECASE)


def direction(row: dict) -> str | None:
    if row.get("origin") == "deposit":  # из строк кафе деньгами владельца считается только оплата с депозита
        return "out" if row.get("status") == poster_rows.SPENT else None
    return "in" if row.get("kind") in IN else "out" if row.get("kind") in OUT else None


def _owned(row: dict) -> bool:
    return row.get("payer") in (None, "self") and row.get("account_owner") in (None, "self") and not row.get("outside_owner")


def state(row: dict) -> str:
    """Проведено — деньги владельца точно двинулись, в том числе оплата с депозита кафе. Переводы, пополнения депозита,
    удержания и чужие счета только показаны, как и вторая строка той же покупки."""
    if same_purchase.silent(row):
        return OTHER
    if review_queue.waiting(row):
        return REVIEW
    if not direction(row):
        return OTHER
    if row["origin"] == "candidate":
        return FACT if row.get("confirmed") else OTHER
    if row["origin"] == "statement":
        # Перевод, у которого вторая сторона не нашлась, считается расходом или доходом, пока пары нет.
        return FACT if row["status"] in ("bank", "transfer_hint") and _owned(row) else OTHER
    return FACT if row["origin"] in ("ledger", "deposit") and _owned(row) else OTHER


def month_rows(book: list[dict], queue: list[dict], month: str) -> list[dict]:
    """Строки истории за месяц и предложения писем, которых в истории ещё нет."""
    asked = {row["id"]: row for row in queue}
    rows = [{**asked.get(row["id"], {}), **row} for row in book if row["movement_day"].startswith(month)]
    known = {row["id"] for row in book}
    rows += [row for row in queue if row["id"] not in known and row["movement_day"].startswith(month) and row.get("open")]
    marked = [{**row, "state": state(row)} for row in rows]
    return sorted(marked, key=lambda r: (r["movement_day"], r["id"]), reverse=True)


def totals(rows: list[dict], wanted: str) -> Sums:
    """Суммы одного вида по направлениям и валютам."""
    found: Sums = {"in": defaultdict(Decimal), "out": defaultdict(Decimal)}
    for row in rows:
        side = direction(row)
        if row["state"] == wanted and side and row.get("amount") and row.get("currency"):
            found[side][row["currency"]] += Decimal(row["amount"])
    return found


def activity(rows: list[dict]) -> dict[str, dict[str, Decimal]]:
    """Разделяет денежный поток по смыслу, сохраняя правила подтверждения и дублей."""
    buckets = ("income", "expense", "refund", "debt_in", "debt_out")
    found = {name: defaultdict(Decimal) for name in buckets}
    for row in rows:
        side = direction(row)
        if (row["state"] != FACT or not side
                or not row.get("amount") or not row.get("currency")):
            continue
        kind = row.get("kind")
        bucket = ("debt_" + side if kind in ledger.DEBTS else "refund" if kind == "refund"
                  else "income" if side == "in" else "expense")
        found[bucket][row["currency"]] += Decimal(row["amount"])
    return found


def by_day(rows: list[dict]) -> dict[str, list[dict]]:
    days: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        days[row["movement_day"]].append(row)
    return days


def counts(rows: list[dict]) -> Counter[str]:
    return Counter(row["state"] for row in rows)


def _name(row: dict) -> str:
    if txs := row.get("txs"):
        return txs[0]["counterparty"] or txs[0]["description"] or ""
    if row["origin"] == "statement":
        return ""  # без ленты операций выписка не называет получателя
    return row["title"].partition(" · ")[2] if row["origin"] == "candidate" else row["title"]


def _link(row: dict, paid: dict[int, Link]) -> Link | None:
    """Операция закрыла долг, повторяющийся план или платёж обязательства: связь записана в данных."""
    if known := next((paid[tx["id"]] for tx in row.get("txs", []) if tx["id"] in paid), None):
        return known
    settles = row["kind"] in ledger.DEBTS or row["kind"] in ledger.PLANS and row.get("repeat") == "monthly"
    return Link(f"plan:{row['id']}") if settles else None


def moves(book: list[dict], paid: dict[int, Link]) -> list[Move]:
    """Материал для прогноза: всё, что прошло по счетам владельца, и покупки по карте, даже не разобранные.

    `paid` — операции, которыми закрыты платежи обязательств."""
    found = []
    for row in book:
        side = direction(row)
        if (not side or same_purchase.silent(row) or not row.get("amount") or row["origin"] in ("deposit", "feed")
                or row.get("outside_owner") or "other" in (row.get("payer"), row.get("account_owner"))
                or row.get("classification") in ("hold", "declined", "offer", "bill")
                or row.get("status") in ("hold", own_transfers.STATUS)):
            continue
        said = " ".join(tx[field] or "" for tx in row.get("txs", []) for field in ("explanation", "description"))
        topic = f"{row['title']} {row.get('category') or ''} {said}"
        if _TO_SELF.search(topic):
            continue
        found.append(Move(date.fromisoformat(row["movement_day"]), Decimal(row["amount"]), row["currency"], side, _name(row),
                          row.get("account") or "", topic, _link(row, paid), row["origin"] == "statement" or bool(row.get("txs"))))
    return found
