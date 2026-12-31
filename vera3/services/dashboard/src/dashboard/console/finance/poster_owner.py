"""Чья операция Poster: решение владельца, затем признаки самого Poster, затем изменение остатка депозита."""
from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from vera_shared.finance.deposit_repo import (
    CHARGED,
    DIVIDEND,
    MISSING,
    OP_TYPE,
    ORDER,
    TOPUP,
)

from dashboard.console.finance import poster_coverage

# Основание хранится в raw.proof. Своей операцию делают client и payee, остальное — повод спросить.
BY_CLIENT, BY_PAYEE, BY_MENTION, BY_ID = "client", "verified_full_payee", "mention", "listed"
Point = tuple[datetime, Decimal]
# Всё, что в комментарии выплаты не называет получателя. Назначение расхода оставляем для проверки.
_NOT_A_PAYEE = [re.compile(pattern) for pattern in (
    r"created by \S*?@[a-z0-9.-]+",
    r"\b(?:со?\s+)?сч[её]та?\b(?:\s+(?!дивиденд)\w+[аяыи]\b)?",
    r"\d[\d.,\s]*(?:(?:млн|тыс|[тк])\b)?",
    r"\b(?:дивиденд\w*|dividends?|часть|остаток|перевод|первая|вторая|половина)\b",
    r"[.,:;()—–-]",
)]


def is_only_payee(comment: str, verified_name: str) -> bool:
    """В комментарии выплаты один получатель, и это владелец. Любое лишнее слово — уже не «только он»."""
    rest = comment.casefold()
    for pattern in _NOT_A_PAYEE:
        rest = pattern.sub(" ", rest)
    return len(verified_name.split()) >= 2 and " ".join(rest.split()) == verified_name


@dataclass(frozen=True)
class Owner:
    """mine — чья операция (None — неизвестно), rule — своей её считает правило, а не только решение кнопкой."""

    mine: bool | None
    rule: bool = False
    purpose: str = "own_transfer"


def key(op: str, number: str) -> str:
    return f"{op}:{number}"


def fingerprint(row: Mapping) -> str:
    """Что именно видел владелец: операция, категория, хеш комментария, сумма, время и способ оплаты."""
    facts = (row["op"], row["number"], row["category"], row["comment"], format(Decimal(str(row["amount"])), ".2f"),
             row["at"].astimezone(UTC).isoformat(), row["method"])
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


def decided(row: Mapping, decisions: Mapping[str, Mapping]) -> bool | None:
    """Решение действует, пока строка та же. Отказ держится и при новой сумме, пока комментарий прежний."""
    decision = decisions.get(key(row["op"], row["number"]))
    if decision and (decision["seen"] == fingerprint(row)
                     or decision["mine"] is False and row["comment"] and decision.get("comment") == row["comment"]):
        return decision["mine"]
    return None


def _drained(row: Mapping) -> bool:
    """Депозита не хватило на весь чек: сразу после него на депозите ноль."""
    return (row["op"] == OP_TYPE and row["state"] == CHARGED and row["check_sum"] is not None
            and Decimal(str(row["check_sum"])) > -Decimal(str(row["amount"])) > 0)


def _proven(rows: Iterable[Mapping], verdicts: Mapping[object, bool | None], points: Iterable[Point],
            covered: poster_coverage.Window) -> set[object]:
    """Пополнения, без которых остаток не сходится: между двумя известными остатками не хватает ровно этой суммы."""
    rows = [r for r in rows if r["op"] in (OP_TYPE, TOPUP) and r["state"] in (CHARGED, MISSING)]
    known = sorted([*points, *((r["at"], Decimal(0)) for r in rows if _drained(r))])
    times, windows = [at for at, _ in known], defaultdict(list)
    for row in rows:
        windows[bisect_left(times, row["at"])].append(row)
    found = set()
    for n, inside in windows.items():
        if not n or n == len(known) or not covered(times[n - 1], times[n]) or any(r["state"] == MISSING for r in inside):
            continue
        amounts = {r["id"]: Decimal(str(r["amount"])) for r in inside}
        gap = known[n][1] - known[n - 1][1] - sum(amounts[r["id"]] for r in inside if verdicts[r["id"]])
        same = [r["id"] for r in inside if verdicts[r["id"]] is None and amounts[r["id"]] == gap]
        if len(same) != 1 or not gap:
            continue
        # Count alternatives including signed withdrawals and zero-sum additions.
        ways = {Decimal(0): 1}
        for ident, amount in amounts.items():
            if verdicts[ident] is not None:
                continue
            updated = ways.copy()
            for total, count in ways.items():
                target = total + amount
                updated[target] = min(2, updated.get(target, 0) + count)
            ways = updated
            if ways.get(gap) == 2 or len(ways) > 8192:
                break
        else:
            if ways.get(gap) == 1:
                found.update(same)
    return found


def owners(rows: Collection[Mapping], decisions: Mapping[str, Mapping], points: Iterable[Point],
           *, covered: poster_coverage.Window | None = None) -> dict[object, Owner]:
    """Чеки Poster отдаёт по id клиента. Для операций кафе решение владельца сильнее правила."""
    rule = {r["id"]: (r["op"] in (OP_TYPE, ORDER) or (r["op"], r["proof"]) in
                      ((TOPUP, BY_CLIENT), (DIVIDEND, BY_PAYEE))) for r in rows}
    answers = {r["id"]: decided(r, decisions) for r in rows}
    verdicts = {ident: answers[ident] if answers[ident] is not None else sure or None for ident, sure in rule.items()}
    proven = _proven(rows, verdicts, points, covered) if covered else set()
    return {r["id"]: Owner(True if r["id"] in proven else verdicts[r["id"]],
                           rule[r["id"]] or r["id"] in proven,
                           decisions[key(r["op"], r["number"])].get("purpose", "own_transfer")
                           if answers[r["id"]] is True else "own_transfer")
            for r in rows}
