"""Ответ владельца запоминается правилом для таких же операций: когда это возможно."""

from __future__ import annotations

from vera_shared.finance.explain_rules import identifies, recipient
from vera_shared.finance.recipient_name import numbered

PATTERN_MAX = 160  # длина fin_explain_rules.pattern: получатель длиннее целиком не хранится — правила нет


SHOP = "card"  # покупка по карте: получатель — магазин или сервис. У остальных операций получатель может быть человеком


def for_next(name: str | None) -> bool:
    """Станет ли ответ владельца правилом для таких же операций. Нужен названный получатель: по номеру карты, номеру
    заказа или общим словам банка одинаковые операции не узнать."""
    return bool(name) and len(recipient(name)) <= PATTERN_MAX and not numbered(name) and identifies(name)
