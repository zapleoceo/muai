"""Текст вопроса владельцу: кто, сколько операций, сумма, период и что ответить. Чистые функции.

Текст собирает код из самих операций, поэтому он верен и после того, как в вопрос вошли новые операции или вышли
объяснённые. Слова модели, номера операций и поля сверки владельцу не показываются.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from vera_shared.finance.recipient_name import identifies, seller_name

MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября",
          "декабря")


@dataclass(frozen=True)
class Operation:
    who: str | None
    description: str | None
    amount: Decimal
    currency: str | None
    day: date


def _count(number: int, one: str, few: str, many: str) -> str:
    tail = number % 100
    word = many if 11 <= tail <= 14 else {1: one, 2: few, 3: few, 4: few}.get(number % 10, many)
    return f"{number} {word}"


def _sum(found: list[Operation]) -> str:
    totals: dict[str, Decimal] = {}
    for one in found:
        currency = one.currency or ""
        totals[currency] = totals.get(currency, Decimal(0)) + abs(one.amount)
    return " и ".join(f"{total:,.2f} {currency}".strip().replace(",", " ").replace(".", ",").replace(",00", "")
                      for currency, total in sorted(totals.items()))


def _day(day: date, *, year: bool = True) -> str:
    return f"{day.day} {MONTHS[day.month - 1]}" + (f" {day.year}" if year else "")


def _period(found: list[Operation]) -> str:
    first, last = min(one.day for one in found), max(one.day for one in found)
    if first == last:
        return _day(first)
    return f"с {_day(first, year=first.year != last.year)} по {_day(last)}"


def _who(one: Operation) -> str:
    said = " ".join((one.who or "").split())
    if identifies(said):
        return seller_name(said)
    if said:
        return f"Получатель не назван («{said}»)"
    words = " ".join((one.description or "").split())[:100]
    return f"«{words}»" if words else "Получатель не назван"


def question(operations: Iterable[Operation]) -> str:
    found = list(operations)
    income = all(one.amount > 0 for one in found)
    kinds = ("поступление", "поступления", "поступлений") if income else ("списание", "списания", "списаний")
    what = kinds[0] if len(found) == 1 else _count(len(found), *kinds)
    text = f"{_who(found[0])}: {what} на {_sum(found)}, {_period(found)}. "
    if len(found) == 1:
        return text + ("От кого и за что эти деньги?" if income else "За что это?")
    return text + ("От кого и за что эти деньги?" if income else "За что эти списания?") + (
        " Если ответ общий, отметьте все и ответьте один раз.")
