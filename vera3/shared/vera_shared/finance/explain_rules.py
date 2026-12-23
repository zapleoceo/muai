"""Правила понимания транзакций без модели (T1 §8.4, шаг 1, часть F5).

Чистые функции: ничего не читают и не пишут. Подходящий счёт отбирает вызывающий по
`vera_shared.finance.scope.confirmed_refs`; сюда приходят только операции личного контура.
Не угадываем: нет правила — `None`, дальше работают `/context/transaction` и очередь.
"""

from __future__ import annotations

import re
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


def recipient(name: str | None) -> str:
    """Получатель для сравнения целиком: без различия регистра и пробелов, как группа похожих у Финансиста."""
    return " ".join((name or "").split()).casefold()


_MASK = "*•●∙#"
_NUMBER_WORDS = frozenset((
    "карта карту карты карте картка картку картки card visa mastercard счет счёт счета счёта рахунок рахунку"
    " account iban перевод переказ transfer from").split())


def identifies(name: str | None) -> bool:
    """Называет ли поле получателя кого-то. Номер карты или счёта, в том числе скрытый звёздочками, — нет."""
    said = recipient(name)
    words = re.findall(r"[^\W\d_]+", said)
    if not any(sign.isdigit() or sign in _MASK for sign in said):
        return bool(words)
    return any(len(word) > 2 and word not in _NUMBER_WORDS and set(word) - set("xх") for word in words)


@dataclass(frozen=True)
class OwnerRule:
    """Правило владельца: ответ на разбор «неизвестной» становится правилом для похожих операций."""

    id: int
    pattern: str  # подстрока контрагента или описания без учёта регистра; при exact — получатель целиком
    explanation: str
    direction: str | None = None  # "in" | "out" | None — любое
    currency: str | None = None
    exact: bool = False  # правило из ответа владельца: тот же получатель целиком и тот же счёт
    account_id: int | None = None
    version: int = 1
    source_ref: str | None = None  # ответ владельца, из которого взято правило
    answered_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class Candidate:
    """Кандидат на проверку, не объяснение: в журнал объяснений не пишется."""

    rule: str
    linked_tx_id: int


@dataclass(frozen=True)
class Explained:
    explanation: str
    explained_by: str  # rule | owner
    confidence: float
    rule: str  # own_transfer | owner_rule:<id>
    linked_tx_id: int | None = None


def transfer_candidate(tx: Tx, others: Iterable[Tx]) -> Candidate | None:
    """Кандидат на перевод между своими счетами: та же сумма и валюта, обратный знак, другой счёт, ±2 ч.

    Это только признак для проверки: независимые приход и расход могут совпасть. Объяснением он не является.
    Если подходит больше одной операции, кандидата нет.
    """
    if tx.amount == 0:
        return None
    pairs = [o for o in others
             if o.id != tx.id and o.account_id != tx.account_id and o.amount == -tx.amount
             and (o.currency or "") == (tx.currency or "") and abs(o.at - tx.at) <= OWN_TRANSFER_WINDOW]
    return Candidate("own_transfer", pairs[0].id) if len(pairs) == 1 else None


# Слова банка, которые прямо называют другой смысл операции: такая пара — совпадение сумм, а не перевод себе.
_OTHER_PURPOSE = re.compile(
    r"\b(зарплат|заробітн|salary|payroll|покупк|купівл|purchase|возврат|повернення|refund|cashback|кэшб|кешб"
    r"|процент|відсотк|interest|штраф|налог|подат)", re.IGNORECASE)


def names_other_purpose(tx: Tx) -> bool:
    return bool(_OTHER_PURPOSE.search(f"{tx.counterparty_raw or ''} {tx.description or ''}"))


def transfer_pairs(operations: Iterable[Tx]) -> dict[int, int]:
    """Взаимные кандидаты: каждая из двух операций подходит только другой. Обе стороны есть в ответе."""
    alike: dict[tuple[Decimal, str], list[Tx]] = {}
    for tx in operations:
        alike.setdefault((abs(tx.amount), tx.currency or ""), []).append(tx)
    found = {tx.id: pair.linked_tx_id for group in alike.values() for tx in group
             if (pair := transfer_candidate(tx, group))}
    return {one: other for one, other in found.items() if found.get(other) == one}


def own_transfer(tx: Tx, others: Iterable[Tx], confirmed: Iterable[frozenset[int]] = ()) -> Explained | None:
    """Перевод между своими счетами — только для подтверждённой пары (общий идентификатор или иной признак,
    который устанавливает вызывающий). Совпавшая по сумме и времени пара без подтверждения — лишь кандидат."""
    found = transfer_candidate(tx, others)
    if found is None or frozenset((tx.id, found.linked_tx_id)) not in set(confirmed):
        return None
    return Explained("Перевод между своими счетами", "rule", 0.95, "own_transfer", found.linked_tx_id)


def _fits(rule: OwnerRule, tx: Tx, text: str, name: str, direction: str) -> bool:
    if not rule.pattern.strip() or rule.direction not in (None, direction) or rule.currency not in (None, tx.currency):
        return False
    if rule.exact:  # похожий, но другой получатель, чужой счёт и номер вместо имени не подходят; без счёта правила нет
        return identifies(rule.pattern) and rule.account_id is not None and rule.account_id == tx.account_id and name == recipient(rule.pattern)
    return rule.pattern.casefold() in text


def owner_rule(tx: Tx, rules: Iterable[OwnerRule]) -> Explained | None:
    text = f"{tx.counterparty_raw or ''} {tx.description or ''}".casefold()
    direction = "in" if tx.amount > 0 else "out"
    name = recipient(tx.counterparty_raw)
    found = [r for r in rules if _fits(r, tx, text, name, direction)]
    if not found:
        return None
    # Точное правило из ответа сильнее подстроки; затем самое конкретное, при равенстве — свежее.
    best = max(found, key=lambda r: (r.exact, len(r.pattern), r.id))
    return Explained(best.explanation, "owner", 1.0, f"owner_rule:{best.id}")


def explain(tx: Tx, others: Iterable[Tx], rules: Iterable[OwnerRule],
            confirmed: Iterable[frozenset[int]] = ()) -> Explained | None:
    """Порядок: правило владельца, затем подтверждённый перевод. Кандидат на перевод правило владельца не перекрывает."""
    return owner_rule(tx, rules) or own_transfer(tx, others, confirmed)
