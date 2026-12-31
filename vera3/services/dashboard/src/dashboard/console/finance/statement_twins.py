"""Строки, похожие на одну покупку. Сходство — не доказательство: считаются все, сомнение видно в строке.

Подбор один к одному: вариант, при котором другой строке пары уже не достанется, не предлагается. Осталось
несколько вариантов — показаны все, выбирает человек.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from dashboard.console.finance import fx_days, same_purchase
from dashboard.console.finance.same_purchase import (
    CHARGE,
    LETTER,
    NEAR,
    RECEIPT,
    STATEMENT,
    Groups,
    coded,
    days_apart,
    equal,
    exchanged,
    moved_on,
    ref,
    sort,
)

MAYBE = "maybe"
PAIR_QUESTION = "pair"
Row = dict[str, Any]
Edges = dict[int, list[int]]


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


def _nearby(rows: list[Row]) -> Callable[[Row], list[int]]:
    """Номера строк не дальше `NEAR` дней от данной, по порядку. Дальше пары не бывает, сравнивать там нечего."""
    days: dict[date, list[int]] = defaultdict(list)
    for n, row in enumerate(rows):
        days[date.fromisoformat(moved_on(row))].append(n)

    def near(row: Row) -> list[int]:
        day = date.fromisoformat(moved_on(row))
        return sorted(n for shift in range(-NEAR, NEAR + 1) for n in days.get(day + timedelta(shift), ()))
    return near


def find(groups: Groups, days: fx_days.Days) -> list[tuple[Row, Row]]:
    """Похожие и ещё не решённые пары строк. Строка, чья покупка уже собрана частично, остаётся в подборе."""
    kinds: dict[str, list[Row]] = {LETTER: [], RECEIPT: [], CHARGE: [], STATEMENT: []}
    for row in groups.rows.values():
        if ref(row) not in groups.exact and not row.get("statement_verified") and not row.get("stub"):
            kinds[sort(row)].append(row)

    def open_(one: Row, two: Row) -> bool:
        return groups.automatic(ref(one), ref(two))

    def paid(note: Row, charge: Row) -> bool:
        return days_apart(note, charge) >= 0 and (equal(note, charge) or exchanged(note, charge, days) or coded(note, charge))

    def pairs(left: str, right: str, alike: Callable[[Row, Row], bool]) -> list[tuple[Row, Row]]:
        ones = [r for r in kinds[left] if right not in map(sort, groups.of[ref(r)])]
        twos = [r for r in kinds[right] if left not in map(sort, groups.of[ref(r)])]
        near = _nearby(twos)
        edges = {i: [j for j in near(one) if alike(one, twos[j]) and open_(one, twos[j])] for i, one in enumerate(ones)}
        return [(ones[i], twos[j]) for i, j in possible(edges)]

    receipts = kinds[RECEIPT]
    near_receipts = _nearby(receipts)
    return [*pairs(LETTER, STATEMENT, equal), *pairs(RECEIPT, STATEMENT, equal), *pairs(CHARGE, STATEMENT, equal),
            *pairs(LETTER, CHARGE, paid), *pairs(RECEIPT, CHARGE, paid), *pairs(RECEIPT, LETTER, equal),
            *((one, receipts[m]) for n, one in enumerate(receipts) for m in near_receipts(one)
               if m > n and equal(one, receipts[m]) and open_(one, receipts[m]))]


def options(groups: Groups, pairs: list[tuple[Row, Row]]) -> dict[str, dict[str, Row]]:
    """Варианты каждой строки из `find`. Связанные строки — одна покупка и один вариант."""
    found: dict[str, dict[str, Row]] = {}
    for one, two in pairs:
        for row, other in ((one, two), (two, one)):
            main = groups.main(ref(other))
            found.setdefault(ref(row), {})[ref(main)] = main
    return found


def _alone(groups: Groups, found: dict[str, dict[str, Row]], side: str) -> bool:
    return len({main for row in groups.of[side] for main in found.get(ref(row), {})}) == 1


def suggested(groups: Groups, days: fx_days.Days) -> dict[str, tuple[Row, Row, bool]]:
    """Покупки, которые, возможно, одна: что связать, с чем и единственный ли это вариант. Письма о разных видах операций
    (покупка в кафе и перевод человеку) единственным вариантом не считаются."""
    found = options(groups, find(groups, days))
    pairs = {}
    for side, choices in found.items():
        for other in choices.values():
            keep, extra = sorted((groups.main(side), other), key=same_purchase.order)
            differ = same_purchase.letter(keep) and same_purchase.letter(extra) and any(
                keep.get(name) and extra.get(name) and keep[name] != extra[name] for name in ("category", "classification"))
            pairs[same_purchase.key(ref(keep), ref(extra))] = (
                extra, keep, _alone(groups, found, ref(keep)) and _alone(groups, found, ref(extra)) and not differ)
    return pairs


def _tangles(pairs: list[tuple[Row, Row]]) -> list[list[str]]:
    """Строки, связанные похожестью напрямую или через другие: на каждую такую группу нужен один ответ."""
    groups: dict[str, list[str]] = {}
    for one, two in pairs:
        mine, theirs = (groups.setdefault(ref(row), [ref(row)]) for row in (one, two))
        if mine is not theirs:
            mine += theirs
            groups.update(dict.fromkeys(theirs, mine))
    return list({id(group): group for group in groups.values()}.values())


def mark(groups: Groups, days: fx_days.Days) -> None:
    """Ставит похожим строкам `twin: maybe` и варианты `twins`. Счёт и сумма те же, а пару выбрать нельзя — одна строка
    группы несёт вопрос владельцу (`asks`)."""
    pairs = find(groups, days)
    found = options(groups, pairs)
    for side, choices in found.items():
        groups.rows[side].update(twin=MAYBE, ref=side, twins=[same_purchase.brief(other) for other in choices.values()])
    for group in _tangles([pair for pair in pairs if same_purchase.alike(*pair, review=True)]):
        if any(groups.rows[side].get("asks") for side in group):
            continue
        groups.rows[max(group, key=lambda side: (len(found[side]), side))]["asks"] = PAIR_QUESTION
