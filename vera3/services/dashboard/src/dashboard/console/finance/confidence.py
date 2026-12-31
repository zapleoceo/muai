"""Насколько оценке можно верить: по размеру выборки и разбросу, не по статистической гарантии."""
from __future__ import annotations

from decimal import Decimal

LOW, MEDIUM, HIGH = "low", "medium", "high"
TEXT = {LOW: "низкая", MEDIUM: "средняя", HIGH: "высокая"}
MANY_SAMPLES, SOME_SAMPLES = 6, 3
MANY_WEEKS, SOME_WEEKS = 26, 8


def said(level: str) -> str:
    return f". Уверенность: {TEXT[level]}"


def of_series(samples: int, months: int = 1, mixed: bool = False) -> str:
    """Редкому ряду нужно больше повторов: три квартала подряд могли совпасть случайно."""
    if mixed or samples < SOME_SAMPLES + (months > 1):
        return LOW
    return HIGH if samples >= MANY_SAMPLES else MEDIUM


def of_weeks(weeks: int, active: int, low: Decimal, center: Decimal, high: Decimal) -> str:
    if weeks < SOME_WEEKS or active < SOME_SAMPLES + 1:
        return LOW
    return HIGH if weeks >= MANY_WEEKS and active * 2 >= weeks and high - low <= center else MEDIUM
