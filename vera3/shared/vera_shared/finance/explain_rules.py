"""Правила понимания транзакций без модели (T1 §8.4, шаг 1, часть F5).

Чистые функции: ничего не читают и не пишут. Подходящий счёт отбирает вызывающий по
`vera_shared.finance.scope.confirmed_refs`; сюда приходят только операции личного контура.
Не угадываем: нет правила — `None`, дальше работают `/context/transaction` и очередь.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from vera_shared.finance.recipient_name import identifies, recipient

OWN_TRANSFER_WINDOW = timedelta(hours=2)
CLOSE = timedelta(minutes=5)  # банк проводит обе стороны сразу; единственность проверяется шире, за два часа


@dataclass(frozen=True)
class Tx:
    id: int
    account_id: int
    at: datetime
    amount: Decimal  # со знаком: расход < 0
    currency: str | None
    counterparty_raw: str | None = None
    description: str | None = None
    op_type: str | None = None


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
    op_type: str | None = None  # вид операции из ответа; None — прежнее правило, вид любой
    # Владелец сузил правило до счёта из ответа. Без миграции 139 сужено всегда; с ней — только по решению владельца.
    narrowed: bool = True
    auto_from: datetime | None = None  # раньше этого момента правило само ничего не записывает (миграция 139)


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


def own_transfer_pairs(operations: Iterable[Tx]) -> dict[int, int]:
    """Пары, похожие на перевод себе: взаимные, проведены почти сразу, другого смысла банк не назвал."""
    known = {tx.id: tx for tx in operations}
    return {one: other for one, other in transfer_pairs(known.values()).items()
            if abs(known[one].at - known[other].at) <= CLOSE
            and not any(names_other_purpose(known[side]) for side in (one, other))}


# Так банк называет обе стороны перевода себе: «Переказ на картку» и «З білої картки». Вид карты или валюта счёта
# обязательны: «З картки <имя>» — чужой перевод. Совпадение целиком, поэтому имя рядом признак снимает.
_ACCOUNT = r"(?:картк|карт|рахун|сч[её]т)\w*"
_SORT = (r"(?:біл[оу]|чорн[оу]|платинов|залізн|золот|доларов|гривнев|євро|злотов|валютн|бел[оу]|ч[её]рн[оу]|железн"
         r"|долларов)\w*")
_SENT = re.compile(rf"(?:переказ|перевод)\s+на\s+(?:{_SORT}\s+)?{_ACCOUNT}", re.IGNORECASE)
_CAME = re.compile(rf"(?:з|із|зі|с|со)\s+{_SORT}\s+{_ACCOUNT}", re.IGNORECASE)


TO_SELF = "Перевод между своими"  # готовый ответ владельца в ленте
# Готовые ответы ленты «в одно нажатие»; «Другое» — свой текст
PRESETS = ("Еда и кафе", "Транспорт", "Подписки и сервисы", "Дом и быт", TO_SELF, "Доход", "Налоги и сборы")


def named_own(one: Tx, other: Tx) -> bool:
    """Банк сам назвал пару переводом между счетами владельца: в обеих половинах, без магазина и другого человека."""
    out, into = sorted((one, other), key=lambda tx: tx.amount)
    return all(tx.op_type != "card" and not (tx.counterparty_raw or "").strip()
               and said.fullmatch((tx.description or "").strip()) for tx, said in ((out, _SENT), (into, _CAME)))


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
    if rule.op_type not in (None, tx.op_type):  # покупка по карте и перевод с одним именем — разные операции
        return False
    if rule.exact:  # похожий, но другой получатель и номер вместо имени не подходят; без счёта правила нет
        return rule.account_id is not None and name == recipient(rule.pattern) and identifies(rule.pattern)
    return rule.pattern.casefold() in text


def owner_rule(tx: Tx, rules: Iterable[OwnerRule], revoked: Iterable[OwnerRule] = (),
               withdrawn: Collection[int] = ()) -> Explained | None:
    """`revoked` — отозванные правила, `withdrawn` — операции, с которых запись кода снята: правило другого счёта там
    не действует, пока владелец не ответил на этом счёте снова."""
    text = f"{tx.counterparty_raw or ''} {tx.description or ''}".casefold()
    direction = "in" if tx.amount > 0 else "out"
    name = recipient(tx.counterparty_raw)
    found = [r for r in rules if _fits(r, tx, text, name, direction)]
    own = [r for r in found if r.exact and r.account_id == tx.account_id]
    # Чужие счета сюда не приходят, их отсекает контур вызывающего: «другой счёт» здесь тоже свой.
    wide = [r for r in found if r.exact and not r.narrowed]
    if not own and wide:
        if tx.id in withdrawn or any(r.exact and r.account_id == tx.account_id and _fits(r, tx, text, name, direction)
                                     for r in revoked):
            return None
        # Прежний ответ (вид не записан) на другой счёт не переходит, но показывает, что ответы расходятся.
        said = [*wide, *(r for r in found if r.exact and r.op_type is None)]
        if len({" ".join(r.explanation.split()).casefold() for r in said}) > 1:
            return None
    found = own or wide or [r for r in found if not r.exact]
    if not found:
        return None
    # Правило своего счёта первым, точное сильнее подстроки; затем самое конкретное, при равенстве — свежее.
    best = max(found, key=lambda r: (r.op_type is not None, len(r.pattern), r.id))
    return Explained(best.explanation, "owner", 1.0, f"owner_rule:{best.id}")


class RuleIndex:
    """Правила по получателю. Точное правило подходит только своему получателю, поэтому операция сверяется
    с ним и с правилами-подстроками, а не со всеми подряд."""

    def __init__(self, rules: Iterable[OwnerRule]) -> None:
        self._exact: dict[str, list[OwnerRule]] = {}
        self._loose: list[OwnerRule] = []
        for rule in rules:
            if rule.exact:
                self._exact.setdefault(recipient(rule.pattern), []).append(rule)
            else:
                self._loose.append(rule)

    def near(self, counterparty_raw: str | None) -> list[OwnerRule]:
        return [*self._exact.get(recipient(counterparty_raw), ()), *self._loose]


def explain(tx: Tx, others: Iterable[Tx], rules: Iterable[OwnerRule],
            confirmed: Iterable[frozenset[int]] = (), revoked: Iterable[OwnerRule] = (),
            withdrawn: Collection[int] = ()) -> Explained | None:
    """Порядок: правило владельца, затем подтверждённый перевод. Кандидат на перевод явное правило не перекрывает, а
    правило из ответа (`exact`) половину пары, похожей на перевод себе, не объясняет: оно только о получателе."""
    others, rules = list(others), list(rules)
    by_rule = owner_rule(tx, rules, revoked, withdrawn)
    if by_rule and tx.id in own_transfer_pairs([*others, tx]):
        by_rule = owner_rule(tx, [r for r in rules if not r.exact])
    return by_rule or own_transfer(tx, others, confirmed)
