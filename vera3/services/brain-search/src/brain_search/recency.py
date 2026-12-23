"""Надбавка за свежесть к score кандидата.

Без неё «последний разговор» и «что сейчас» отдавали сообщения полугодовой
давности: в score были только текст, смысл и важность. Веса подобраны
12.12.2026 на кандидатах прода (10 вопросов, топ-5): событий не старше двух
недель стало 25 из 50 против 18, а выдача вопросов без слова «последний»
почти не изменилась (4-5 из 5 те же).
"""
from __future__ import annotations

import re
from datetime import datetime

HALF_LIFE_DAYS = 30.0
#: обычный вопрос — только развести почти равных
BASE_WEIGHT = 0.05
#: вопрос прямо про последнее — свежесть сравнима со смысловой близостью
LATEST_WEIGHT = 0.5

_LATEST = re.compile(r"(?<!\w)(?:последн|недавн|свеж|сейчас|latest|recent|last\b)", re.IGNORECASE)


def recency_weight(question: str) -> float:
    return LATEST_WEIGHT if _LATEST.search(question) else BASE_WEIGHT


def recency_bonus(occurred_at: object, weight: float, now: datetime) -> float:
    # SQLite в тестах отдаёт дату строкой — без даты надбавки нет
    if weight <= 0 or not isinstance(occurred_at, datetime):
        return 0.0
    age_days = max((now - occurred_at.replace(tzinfo=None)).total_seconds() / 86400, 0.0)
    return weight * 0.5 ** (age_days / HALF_LIFE_DAYS)
