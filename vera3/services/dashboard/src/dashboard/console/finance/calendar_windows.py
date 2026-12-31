"""Доли недельного окна по дням с точным сохранением его суммы."""
from __future__ import annotations

from datetime import date
from decimal import Decimal


def _part(value: str | None, index: int, count: int, quantum: Decimal) -> str | None:
    if value is None:
        return None
    amount = Decimal(value)
    units, remainder = divmod(int(amount / quantum), count)
    return format((units + int(index < remainder)) * quantum, "f")


def on(entries: list[dict], day: str) -> list[dict]:
    """Точечный план остаётся точечным, окно даёт только долю выбранного дня."""
    found = []
    for entry in entries:
        start, end = entry.get("window_start"), entry.get("window_end")
        if not start or not end:
            if entry["day"] == day:
                found.append(entry)
            continue
        if not start <= day <= end:
            continue
        index = (date.fromisoformat(day) - date.fromisoformat(start)).days
        count = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        exponents = [Decimal(entry[field]).as_tuple().exponent for field in ("amount", "min", "max")
                     if entry.get(field) is not None]
        quantum = Decimal(1).scaleb(min([-2, *exponents]))
        found.append({**entry, "key": entry["key"] + ":" + day, "day": day, "window_day": True,
                      **{field: _part(entry.get(field), index, count, quantum) for field in ("amount", "min", "max")}})
    return found
