"""Операция без контрагента: по каким словам банка её можно объединить с похожими. Чистые функции.

Описание заменяет получателя только для группировки вопросов. Подтверждённым контрагентом оно не становится,
правила из него не создаются.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from dashboard.console.financier.suggestions import fingerprint

PREFIX = "text:"
GROUP = len(PREFIX) + 32  # длина ключа группы, дальше в ключе предложения идут ответ и номер ревизии
Row = dict[str, Any]
_PENDING = re.compile(r" · ожидает$")
# Заготовка источника вместо магазина: одинаковые слова ещё не значат одного получателя.
_NO_MERCHANT = re.compile(r"(?:покупка|оплата|возврат) по карте(?: · bybit)?")

# Слова об операции, а не о том, кому она: ответ об одной другим не подходит.
_NO_PAYEE = re.compile(r"(?:перевод|переказ|плат[её]ж|оплата|покупка|возврат|пополнение|поповнення|снятие|зняття)"
                       r"(?: (?:с карты|на карту|з картки|на картку|по карте))?(?: · bybit)?|(?:deposit|withdrawal)\b.*|\w+ → \w+")


def wording(tx: Mapping[str, Any]) -> str | None:
    """Слова описания, если контрагента нет."""
    if (tx.get("counterparty_raw") or "").strip():
        return None
    text = " ".join((tx.get("description") or "").split()).casefold()
    return _PENDING.sub("", text) or None


def without_merchant(tx: Mapping[str, Any]) -> bool:
    text = wording(tx)
    return text is not None and _NO_MERCHANT.fullmatch(text) is not None


def names_payee(tx: Mapping[str, Any]) -> bool:
    """Текст банка сам называет получателя, поэтому ответ об одной операции можно предложить остальным."""
    text = wording(tx)
    return text is not None and not without_merchant(tx) and _NO_PAYEE.fullmatch(text) is None


def _key(tx: Mapping[str, Any], *more: Any) -> str:
    side = "in" if Decimal(str(tx["amount"])) > 0 else "out"
    return PREFIX + fingerprint(tx["account_id"], wording(tx), (tx.get("currency") or "").upper(), side, *more)


def payee_key(tx: Mapping[str, Any]) -> str:
    """Описание называет получателя: один счёт, текст, валюта и направление, суммы могут быть разными."""
    return _key(tx, "payee")


def amount_key(tx: Mapping[str, Any]) -> str:
    return _key(tx, "amount", format(Decimal(str(tx["amount"])).normalize(), "f"))


def mark(tx: Mapping[str, Any]) -> str:
    """Отпечаток операции в вопросе: решение владельца действует, пока операция та же."""
    return amount_key(tx)[len(PREFIX):][:8]


def candidates(tx: Mapping[str, Any]) -> tuple[str, ...]:
    """В вопросах каких групп может быть операция."""
    if not wording(tx):
        return ()
    return (amount_key(tx), mixed_key(tx)) if without_merchant(tx) else (payee_key(tx),)


def mixed_key(tx: Mapping[str, Any]) -> str:
    """Покупки без магазина, чья сумма больше не повторяется: один вопрос на счёт и валюту."""
    return _key(tx, "mixed")


def grouped(operations: Iterable[Row], known: frozenset[str] = frozenset()) -> tuple[dict[str, list[Row]], dict[str, list[Row]]]:
    """Операции для одного вопроса: похожие и покупки разных сумм. Общий ли у похожих ответ, решает `names_payee`.

    `known` — группы одной суммы, о которых уже спрашивали: в них остаётся и единственная операция.
    """
    alike: dict[str, list[Row]] = {}
    mixed: dict[str, list[Row]] = {}
    texts = [tx for tx in operations if wording(tx)]
    amounts = Counter(amount_key(tx) for tx in texts if without_merchant(tx))
    for tx in texts:
        if not without_merchant(tx):
            alike.setdefault(payee_key(tx), []).append(tx)
        elif amounts[key := amount_key(tx)] > 1 or key in known:
            alike.setdefault(key, []).append(tx)
        else:
            mixed.setdefault(mixed_key(tx), []).append(tx)
    return alike, mixed


def _money(tx: Row) -> str:
    return f"{abs(Decimal(str(tx['amount']))).normalize():f} {tx['currency'] or ''}".strip()


def question(found: list[Row], *, mixed: bool = False) -> str:
    said = " ".join((found[0]["description"] or "").split())[:200]
    if mixed:
        listed = "; ".join(f"{tx['day']}: {_money(tx)}" for tx in found[:10])
        more = f"; и ещё {len(found) - 10}" if len(found) > 10 else ""
        return f"Банк не назвал магазин: «{said}». Суммы разные: {listed}{more}. Что это за операции?"
    days = [str(tx["day"]) for tx in found]
    when = days[0] if len(found) == 1 else f"с {min(days)} по {max(days)}, операций: {len(found)}"
    if without_merchant(found[0]):
        return f"Банк не назвал магазин: «{said}», каждый раз {_money(found[0])}, {when}. Что это за покупки? Ответ нужен по каждой."
    return f"Получатель не указан, в описании банка: «{said}» ({when}). Кто это и за что платёж?"
