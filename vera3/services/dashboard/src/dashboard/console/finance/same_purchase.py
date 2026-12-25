"""Две строки об одной покупке: письмо о платеже и списание по выписке. Связь записывает владелец, агент или код
операции банка; она хранится отдельно, проводки не меняются. Видны обе строки, в суммах одна."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import Any

from dashboard.console.finance import ledger

STORE = "finance_pairs"
NEAR = 3  # дней между письмом о платеже и списанием
IN, OUT = ("income", "refund", "receivable"), ("expense", "bill", "payable")
BANK = "bank"
Row = dict[str, Any]


@dataclass(frozen=True)
class Link:
    counted: Row
    other: Row
    by: str
    basis: str
    at: str = ""


def day_of(row: Row) -> str:
    return row.get("movement_day") or (row.get("settled") if row["kind"] in ledger.PLANS else row["day"]) or ""


def ref(row: Row) -> str:
    """Ежемесячный платёж — одна запись на все месяцы, поэтому его исполнение различает ещё и день."""
    return f"{row['id']}@{day_of(row)}" if row.get("repeat") == "monthly" else row["id"]


def key(one: str, two: str) -> str:
    return sha256("|".join(sorted((one, two))).encode()).hexdigest()


def letter(row: Row) -> bool:
    return row["id"].startswith("evt-") and row.get("repeat") != "monthly"


def live(row: Row) -> bool:
    """Деньги владельца, которые уже двинулись: только такие строки бывают парой."""
    return (row.get("origin") in (None, "ledger", "statement") and row.get("kind") in (*IN, *OUT) and bool(day_of(row))
            and row.get("status") in (None, "bank") and not row.get("archived") and not row.get("reopened") and not row.get("copy")
            and not row.get("outside_owner") and all(row.get(who) in (None, "self") for who in ("payer", "account_owner")))


def same_side(one: Row, two: Row) -> bool:
    return (one["kind"] in IN) == (two["kind"] in IN)


def days_apart(one: Row, two: Row) -> int:
    return (date.fromisoformat(day_of(two)) - date.fromisoformat(day_of(one))).days


def ordered(one: Row, two: Row) -> tuple[Row, Row]:
    """Первая остаётся в суммах: журнал полнее строки выписки, а списание со счёта точнее письма о нём."""
    first, second = sorted((one, two), key=lambda r: (r.get("origin") == "statement", letter(r), not r.get("account"), day_of(r), r["id"]))
    return first, second


def _by_code(rows: list[Row]) -> list[tuple[Row, Row]]:
    """Письмо и списание с одним кодом операции банка по одной карте. Код повторился — решает человек."""
    codes: dict[str, tuple[list[Row], list[Row]]] = defaultdict(lambda: ([], []))
    for row in rows:
        if row.get("bank_code") and row.get("repeat") != "monthly":
            codes[row["bank_code"].casefold()][not letter(row)].append(row)
    return [(a, b) for letters, charges in codes.values() if len(letters) == len(charges) == 1
            for a, b in [(letters[0], charges[0])]
            if same_side(a, b) and 0 <= days_apart(a, b) <= NEAR and _card(a) == _card(b)]


def _card(row: Row) -> str:
    return (row.get("card") or "")[-4:]


def links(rows: list[Row], docs: list[Row]) -> list[Link]:
    """Действующие связи среди этих строк. Запись убрали в архив — связь молчит, вторая строка снова в суммах."""
    at = {ref(row): row for row in rows if live(row)}
    found: list[Link] = []
    taken: set[str] = set()
    for doc in docs:
        one, two = (at.get(side) for side in doc["pair"])
        if doc["same"] and one and two and same_side(one, two) and not taken & set(doc["pair"]):
            found.append(Link(*ordered(one, two), doc["by"], doc["basis"], doc["at"]))
            taken |= set(doc["pair"])
    decided = {doc["id"] for doc in docs if doc["same"] is not None}
    for one, two in _by_code([row for side, row in at.items() if side not in taken]):
        if key(ref(one), ref(two)) not in decided:
            found.append(Link(*ordered(one, two), BANK, "Совпали карта и код операции банка"))
    return found


def uncounted(book: list[Row], docs: list[Row]) -> frozenset[str]:
    """Записи журнала, чьи деньги уже считает другая запись журнала."""
    return frozenset(link.other["id"] for link in links(book, docs))


def counted(book: list[Row], docs: list[Row]) -> list[Row]:
    skip = uncounted(book, docs)
    return [row for row in book if row["id"] not in skip]


def brief(row: Row) -> dict[str, Any]:
    return {"ref": ref(row), "title": row["title"], "day": day_of(row), "amount": row["amount"], "currency": row["currency"],
            "account": row.get("account") or "", "source": row.get("account_source") or row.get("source") or ""}


def show(operations: list[Row], docs: list[Row]) -> None:
    """Дописывает обеим строкам, с чем они связаны, кем и почему."""
    for link in links(operations, docs):
        link.counted["ref"], link.other["ref"] = ref(link.counted), ref(link.other)
        said = {"by": link.by, "basis": link.basis, "at": link.at}
        link.counted["pair"] = {**brief(link.other), **said, "counted": True}
        link.other["pair"] = {**brief(link.counted), **said, "counted": False}


def silent(row: Row) -> bool:
    """Эти деньги уже в сумме связанной строки."""
    return bool(row.get("copy")) or "pair" in row and not row["pair"]["counted"]
