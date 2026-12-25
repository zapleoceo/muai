"""Строки, похожие на одну покупку. Сходство — не доказательство: считаются обе, сомнение видно в строке.

Подбор один к одному: вариант, при котором другой строке пары уже не достанется, не предлагается. Осталось
несколько вариантов — показаны все, выбирает человек.
"""
from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from dashboard.console.finance import fx_days, same_purchase
from dashboard.console.finance.same_purchase import NEAR, days_apart, letter, same_side

MAYBE = "maybe"
SPREAD = Decimal("0.01")  # курс списания банка отличается от рыночного за тот же день меньше чем на процент
Row = dict[str, Any]
Edges = dict[int, list[int]]


def _equal(one: Row, two: Row) -> bool:
    return (one["currency"] == two["currency"] and Decimal(one["amount"]) == Decimal(two["amount"])
            and same_side(one, two) and abs(days_apart(one, two)) <= NEAR)


def _exchanged(note: Row, charge: Row, days: fx_days.Days) -> bool:
    """Письмо в валюте покупки и списание в валюте счёта с той же карты: курс дня письма, списание не раньше письма."""
    if (note["currency"] == charge["currency"] or not same_side(note, charge) or not note.get("account")
            or note["account"].casefold() != (charge.get("account") or "").casefold() or days_apart(note, charge) > NEAR):
        return False
    market = fx_days.rate(days, same_purchase.day_of(note), note["currency"], charge["currency"])
    return market is not None and abs(Decimal(charge["amount"]) / Decimal(note["amount"]) / market - 1) <= SPREAD


def _grow(edges: Edges, start: int, taken: dict[int, int], seen: set[int]) -> bool:
    for right in edges[start]:
        if right not in seen:
            seen.add(right)
            if right not in taken or _grow(edges, taken[right], taken, seen):
                taken[right] = start
                return True
    return False


def possible(edges: Edges) -> list[tuple[int, int]]:
    """Пары, при которых сложится столько же пар, сколько и всего возможно."""
    taken: dict[int, int] = {}
    for left in edges:
        _grow(edges, left, taken, set())
    busy = set(taken.values())

    def fits(left: int, right: int) -> bool:
        if taken.get(right) == left or right not in taken or left not in busy:
            return True
        rest = {r: owner for r, owner in taken.items() if r != right and owner != left}
        free, seen = edges.keys() - set(rest.values()) - {left}, {right}
        return any(_grow(edges, other, rest, seen) for other in free)
    return [(left, right) for left, options in edges.items() for right in options if fits(left, right)]


def _pairs(ones: list[Row], twos: list[Row], alike: Callable[[Row, Row], bool], refused: set[str]) -> list[tuple[Row, Row]]:
    edges = {i: [j for j, two in enumerate(twos) if alike(one, two)
                 and same_purchase.key(same_purchase.ref(one), same_purchase.ref(two)) not in refused] for i, one in enumerate(ones)}
    return [(ones[i], twos[j]) for i, j in possible(edges)]


def _issued(row: Row) -> bool:
    return (row.get("proof") or "").startswith("issuer:v1:")


def find(operations: list[Row], days: fx_days.Days, refused: set[str]) -> list[tuple[Row, Row]]:
    """Похожие и ещё не решённые пары: журнал и выписка, письмо и внесённое списание, два письма об одной оплате."""
    free = [r for r in operations if same_purchase.live(r) and "pair" not in r and not r.get("statement_verified")]
    book = [r for r in free if r["origin"] == "ledger"]
    notes = [r for r in book if letter(r)]
    charges = [r for r in book if not letter(r) and not r["id"].startswith("bybit-")]
    repeated = [(one, two) for n, one in enumerate(notes) for two in notes[n + 1:]
                if _equal(one, two) and not (_issued(one) and _issued(two))
                and same_purchase.key(same_purchase.ref(one), same_purchase.ref(two)) not in refused]
    return [*_pairs(book, [r for r in free if r["origin"] == "statement"], _equal, refused),
            *_pairs(notes, charges, lambda a, b: days_apart(a, b) >= 0 and (_equal(a, b) or _exchanged(a, b, days)), refused), *repeated]


def mark(operations: list[Row], days: fx_days.Days, refused: set[str]) -> None:
    """Ставит обеим строкам `twin: maybe` и список вариантов `twins`."""
    for one, two in find(operations, days, refused):
        for row, other in ((one, two), (two, one)):
            row.update(twin=MAYBE, ref=same_purchase.ref(row))
            row.setdefault("twins", []).append(same_purchase.brief(other))
