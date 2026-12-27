"""Редактирование текста для общей карточки и квитанции владельца."""
from __future__ import annotations

import re

from vera_shared.redact_view import redact_view


def brief(value: object) -> str:
    """В общей карточке оставляем описание действия без контактов и реквизитов."""
    if not isinstance(value, str):
        return ""
    value = " ".join(redact_view(value).split())[:180]
    if re.search(r"@|https?[:/]|www\.|\d(?:[ .-]?\d){5}|[A-Za-z0-9_-]{26}|[«»<>]", value, re.I):
        return ""
    return value


def outcome(value: object) -> str:
    """Итог диспетчера для квитанции владельца. В общую карточку этот текст не попадает."""
    return " ".join(redact_view(value).split())[:600] if isinstance(value, str) else ""
