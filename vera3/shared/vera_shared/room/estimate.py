"""Effort proposed by the sender and recorded only on successful acceptance."""
from __future__ import annotations

import math
import re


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
