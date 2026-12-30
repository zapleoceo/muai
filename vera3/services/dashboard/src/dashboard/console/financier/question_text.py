"""Текст вопроса владельцу об операциях: что это, сколько, когда. Чистые функции.

Одна мысль в вопросе, до трёх коротких предложений. Текст собирает код из самих операций при показе, поэтому он
верен при любом их составе. Слова модели, номера операций и поля сверки владельцу не показываются.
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


def _day(day: date, today: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1]}" + (f" {day.year}" if day.year != today.year else "")


def _period(found: list[Operation], today: date) -> str:
    first, last = min(one.day for one in found), max(one.day for one in found)
    if first == last:
        return _day(first, today)
    if (first.year, first.month) == (last.year, last.month):
        return f"с {first.day} по {_day(last, today)}"
    return f"с {_day(first, today)} по {_day(last, today)}"


def _name(one: Operation) -> str | None:
    said = " ".join((one.who or "").split())
    return seller_name(said) if identifies(said) else None


def _words(one: Operation) -> str:
    """Что написал банк, когда получателя он не назвал."""
    return " ".join((one.who or one.description or "").split())[:100]


def _fact(found: list[Operation], today: date) -> str:
    """Что произошло, одним предложением без точки."""
    first, income = found[0], all(one.amount > 0 for one in found)
    name = _name(first) if len({_name(one) for one in found}) == 1 else None
    if len(found) > 1:
        if not income and len({one.amount > 0 for one in found}) > 1 and len({abs(one.amount) for one in found}) == 1:
            return f"{_period(found, today)} {_sum(found[:1])} ушло с одного вашего счёта и пришло на другой"
        kinds = ("поступление", "поступления", "поступлений") if income else ("платёж", "платежа", "платежей")
        return f"{f'{name}: ' if name else ''}{_count(len(found), *kinds)} {_period(found, today)}, всего {_sum(found)}"
    moved = f"{_day(first.day, today)} {'пришло' if income else 'ушло'} {_sum(found)}"
    if name:
        return f"{moved} от {name}" if income else f"{moved}, получатель {name}"
    if _words(first):
        return f"{moved}. Банк пишет: «{_words(first)}»"
    return f"{moved}, {'отправитель' if income else 'получатель'} не указан"


def question(operations: Iterable[Operation], guess: str | None = None, *, today: date | None = None) -> str:
    """Вопрос об одной операции или об одинаковых. `guess` — что думает Финансист: тогда вопрос «верно ли это»."""
    found = list(operations)
    fact = _fact(found, today or date.today())
    if guess:
        return f"{fact}. Похоже, это «{' '.join(guess.split()).rstrip('.')}». Верно?"
    if all(one.amount > 0 for one in found):
        return f"{fact}. {'За что это?' if _name(found[0]) else 'От кого и за что?'}"
    return f"{fact}. На что это?"
