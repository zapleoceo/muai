"""Правила понимания транзакций без модели (T1 §8.4, шаг 1, часть F5).

Чистые функции: ничего не читают и не пишут. Подходящий счёт отбирает вызывающий по
`vera_shared.finance.scope.confirmed_refs`; сюда приходят только операции личного контура.
Не угадываем: нет правила — `None`, дальше работают `/context/transaction` и очередь.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

OWN_TRANSFER_WINDOW = timedelta(hours=2)


@dataclass(frozen=True)
class Tx:
    id: int
    account_id: int
    at: datetime
    amount: Decimal  # со знаком: расход < 0
    currency: str | None
    counterparty_raw: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class OwnerRule:
    """Правило владельца: ответ на разбор «неизвестной» становится правилом для похожих операций."""

    id: int
    pattern: str  # подстрока контрагента или описания без учёта регистра
    explanation: str
    direction: str | None = None  # "in" | "out" | None — любое
    currency: str | None = None


@dataclass(frozen=True)
class Explained:
    explanation: str
    explained_by: str  # rule | owner
    confidence: float
    rule: str  # own_transfer | owner_rule:<id>
    linked_tx_id: int | None = None


def own_transfer(tx: Tx, others: Iterable[Tx]) -> Explained | None:
    """Перевод между своими счетами: та же сумма и валюта, обратный знак, другой счёт, ±2 ч.

    Если подходит больше одной операции — это не однозначный перевод, правило молчит.
    """
    if tx.amount == 0:
        return None
    pairs = [o for o in others
             if o.id != tx.id and o.account_id != tx.account_id and o.amount == -tx.amount
             and (o.currency or "") == (tx.currency or "") and abs(o.at - tx.at) <= OWN_TRANSFER_WINDOW]
    if len(pairs) != 1:
        return None
    return Explained("Перевод между своими счетами", "rule", 0.95, "own_transfer", pairs[0].id)


def owner_rule(tx: Tx, rules: Iterable[OwnerRule]) -> Explained | None:
    text = f"{tx.counterparty_raw or ''} {tx.description or ''}".casefold()
    direction = "in" if tx.amount > 0 else "out"
    found = [r for r in rules
             if r.pattern.strip() and r.pattern.casefold() in text
             and r.direction in (None, direction) and r.currency in (None, tx.currency)]
    if not found:
        return None
    best = max(found, key=lambda r: (len(r.pattern), r.id))  # самое конкретное, при равенстве — свежее
    return Explained(best.explanation, "owner", 1.0, f"owner_rule:{best.id}")


def explain(tx: Tx, others: Iterable[Tx], rules: Iterable[OwnerRule]) -> Explained | None:
    """Порядок: свой перевод, затем правила владельца. Остальное — не здесь."""
    return own_transfer(tx, others) or owner_rule(tx, rules)
