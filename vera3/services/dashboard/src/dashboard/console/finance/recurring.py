"""Регулярные платежи и доходы, найденные в операциях: только чтение, ничего не проводит и не сохраняет.

Ряд — одно имя в одной валюте с одним назначением, операции примерно раз в месяц, квартал или год и близкие по сумме. Магазин, куда ходят каждый день,
рядом не считается: операций между первой и последней больше, чем вдвое против месячных.
"""
from __future__ import annotations

import re
from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from functools import cached_property, lru_cache

from vera_shared.finance.recipient_name import identifies, recipient

from dashboard.console.finance import purpose

STEPS = {1: (25, 36), 3: (84, 99), 12: (355, 376)}  # месяцев в периоде → дней между соседними операциями ряда
SPARSE = 24  # редкий период ищут только у редких получателей, а не в каждом магазине
CLOSE = Decimal("0.6")  # меньшая сумма соседней пары к большей
LATE = timedelta(days=10)  # столько ждём операцию после срока, потом ряд считается законченным
ENOUGH, ENOUGH_NAMED = 3, 2  # операций в ряду; двух хватает, если это подписка, жильё, связь или хостинг
_SAID = re.compile(r"подписк|subscr|\bsub\b|premium|аренд|оренд|\brent|жиль|житл|коммунал|комунал|электр|водоканал|"
                   r"интернет|internet|связь|зв.язок|host|хост|domain|домен", re.IGNORECASE)
_NOISE = re.compile(r"\b(?:www|com|inc|ltd|llc|gmbh)\b|\S*\d\S*|[^\w\s]", re.IGNORECASE)


@dataclass(frozen=True)
class Link:
    """Что закрыла операция: долг или план журнала (`plan:…`), платёж обязательства (`owed:…`)."""
    source: str
    live: bool = True  # обязательство ещё действует


@dataclass(frozen=True)
class Move:
    day: date
    amount: Decimal
    currency: str
    direction: str  # "out" | "in"
    name: str
    account: str = ""
    topic: str = ""  # категория или объяснение: подсказывает подписку и коммуналку
    link: Link | None = None
    bank: bool = False  # видна в выписке, а не только записана в журнал или найдена в письме
    account_id: str = ""
    account_source: str = ""
    category: str = ""

    @cached_property
    def purpose(self) -> str:
        return purpose.of(f"{self.name} {self.topic}")

    @cached_property
    def group(self) -> str:
        """Имя, по которому операции складываются в ряд. Пусто, если получатель не назван."""
        return key(self.name) if identifies(self.name) else ""


@dataclass(frozen=True)
class Series:
    moves: tuple[Move, ...]  # от старых к новым
    mixed: bool = False  # часть операций без назначения: ряд предположительный
    months: int = 1  # период ряда

    @property
    def last(self) -> Move:
        return self.moves[-1]

    @property
    def bank(self) -> bool:
        return any(m.bank for m in self.moves)

    def due(self, month: date) -> date | None:
        """Срок в месяце, который начинается с `month`, или None, если он раньше следующего."""
        ahead = (month.year - self.last.day.year) * 12 + month.month - self.last.day.month
        if ahead < 1 or ahead % self.months:
            return None
        return month.replace(day=min(self.last.day.day, monthrange(month.year, month.month)[1]))

    def alive(self, today: date) -> bool:
        years, month = divmod(self.last.day.month - 1 + self.months, 12)
        expected = self.due(date(self.last.day.year + years, month + 1, 1))
        return expected is not None and today <= expected + LATE


@lru_cache(maxsize=16384)
def key(name: str) -> str:
    said = recipient(name)
    return " ".join(_NOISE.sub(" ", said).split()) or said


def _chain(moves: list[Move], end: int, months: int) -> list[Move]:
    """Назад от операции `end`: каждый раз ближайшая к периоду по сроку и близкая по сумме."""
    chain, step = [moves[end]], STEPS[months]
    usual = round(months * 30.4)
    while True:
        last = chain[-1]
        fits = [m for m in moves if step[0] <= (last.day - m.day).days <= step[1]
                and min(m.amount, last.amount) >= CLOSE * max(m.amount, last.amount)]
        if not fits:
            return chain[::-1]
        chain.append(min(fits, key=lambda m: (abs((last.day - m.day).days - usual), abs(m.amount - last.amount))))


def _series(moves: list[Move]) -> Series | None:
    moves = sorted(moves, key=lambda m: m.day)
    periods = STEPS if len(moves) <= SPARSE else (1,)
    return next((found for months in periods if (found := _periodic(moves, months))), None)


def _periodic(moves: list[Move], months: int) -> Series | None:
    recent = [i for i, m in enumerate(moves) if (moves[-1].day - m.day).days < STEPS[months][0]]
    best = max((_chain(moves, i, months) for i in recent), key=lambda c: (len(c), c[-1].day))
    named = any(_SAID.search(f"{m.name} {m.topic}") for m in best)
    between = sum(best[0].day <= m.day <= best[-1].day for m in moves)
    if len(best) < (ENOUGH_NAMED if named and months != 3 else ENOUGH) or between > 2 * len(best):
        return None
    return Series(tuple(best), months=months)


def _parts(group: list[Move]) -> list[Series]:
    """Ряды одного имени: у каждого назначения свой. Назначение, которому не хватило операций, дополняют неназванные."""
    parts: dict[str, list[Move]] = defaultdict(list)
    for move in group:
        parts[move.purpose or ("linked" if move.link else "")].append(move)
    plain = parts.pop("", [])
    own = _series(plain) if plain else None
    found = [own] if own else []
    for part in parts.values():
        if series := _series(part):
            found.append(series)
        elif plain and not own and (series := _series([*part, *plain])):
            found.append(replace(series, mixed=True))
    return found


def find(moves: Iterable[Move], today: date) -> list[Series]:
    """Живые ряды: следующая операция ещё впереди или задержалась не больше чем на `LATE`."""
    groups: dict[tuple[str, str, str, str], list[Move]] = defaultdict(list)
    for move in moves:
        if move.day <= today and move.amount > 0 and move.group:
            groups[move.group, move.currency, move.direction, move.account_id or move.account.casefold()].append(move)
    found = [s for group in groups.values() for s in _parts(group) if s.alive(today)]
    return sorted(found, key=lambda s: (s.last.day, s.last.name))
