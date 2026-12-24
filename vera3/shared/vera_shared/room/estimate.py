"""Оценка собственного рабочего времени агента: ввод, запись остатка и подсказки.

Текущий остаток лежит в `room_tasks.estimate_hours`, история — в `data` событий задачи.
"""
from __future__ import annotations

import math
import re
from typing import Any

MAX_HOURS = 10_000.0

HINT_TAKE = ("Разбери задачу и оцени своё рабочее время, не человека: передай remaining_hours "
             "в room_task_progress (или estimate_hours в room_task_claim).")
HINT_UPDATE = "Обнови остаток своей работы: remaining_hours в room_task_progress."
HINT_REASON = "Оценка выросла: одной строкой напиши почему в estimate_reason."
HINT_BAD = "Оценка не записана: нужно число часов больше 0, например 0,5."


def hours(value: float | str) -> float:
    error = "Укажите положительное число часов, например 1,5"
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            raise ValueError(error)
    elif type(value) not in (int, float):
        raise ValueError(error)
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(error) from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError(error)
    return result


def label(value: float | None) -> str:
    if value is None:
        return ""
    amount = str(value).removesuffix(".0").replace(".", ",")
    return f"\nОценка работы агента — {amount} ч (прогноз)."


def _usable(value: float | str | None) -> float | None:
    if value is None:
        return None
    try:
        result = hours(value)
    except ValueError:
        return None
    return result if result <= MAX_HOURS else None


def record(row: Any, value: float | str | None, reason: str | None = None) -> dict[str, Any]:
    """Put a new remaining estimate on the card and return its journal data."""
    new = _usable(value)
    if new is None:
        return {}
    data: dict[str, Any] = {"previous_estimate_hours": row.estimate_hours, "estimate_hours": new}
    if reason and reason.strip():
        data["estimate_reason"] = reason.strip()
    row.estimate_hours = new
    return data


def claim_hint(row: Any, value: float | str | None, data: dict[str, Any]) -> str | None:
    if value is not None and not data:
        return HINT_BAD
    return HINT_TAKE if row.estimate_hours is None else None


def progress_hint(row: Any, value: float | str | None, data: dict[str, Any]) -> str | None:
    if not data:
        if value is not None:
            return HINT_BAD
        return HINT_TAKE if row.estimate_hours is None else HINT_UPDATE
    before = data["previous_estimate_hours"]
    grew = before is not None and data["estimate_hours"] > before
    return HINT_REASON if grew and "estimate_reason" not in data else None


def hint_field(hint: str | None) -> dict[str, str]:
    """A soft reminder next to the answer: a missing estimate never refuses anything."""
    return {"estimate_hint": hint} if hint else {}
