"""Вопрос «и для следующих таких же»: может ли ответ владельца об операции стать правилом."""

from __future__ import annotations

from vera_shared.finance.explain_rules import identifies, recipient
from vera_shared.finance.recipient_name import numbered

PATTERN_MAX = 160  # длина fin_explain_rules.pattern: получатель длиннее целиком не хранится — правила нет


SHOP = "card"  # покупка по карте: получатель — магазин или сервис. У остальных операций получатель может быть человеком


def for_next(op_type: str, name: str | None) -> bool | None:
    """Может ли ответ стать правилом для следующих операций. True — магазин, False — перевод, None — правила не бывает."""
    if not name or len(recipient(name)) > PATTERN_MAX or numbered(name) or not identifies(name):
        return None
    return op_type == SHOP
