"""Правила плана платежей по обязательству (T1 §17.2, часть F7): чистые функции, без базы и часов.

Правило (`fin_obligations.schedule`):
- `{"period": "once", "due_on": "ГГГГ-ММ-ДД", "amount": "…"}` — разовый платёж в дату;
- `{"period": "once", "due_earliest": "ГГГГ-ММ-ДД", "due_latest": "ГГГГ-ММ-ДД", "due_text": "…"}` — подтверждённое окно (начало необязательно);
- `{"period": "monthly", "day": 1..31, "start": "ГГГГ-ММ", "until": "ГГГГ-ММ"?, "amount": "…"}`; вместо дня можно задать `"window": "month"`.
`"estimate": true` — сумма ориентировочная.
"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

HORIZON_MONTHS = 3
OPEN = ("planned", "due", "overdue")
SETTLED = ("paid", "partly_paid")
# Пересчёт правит только свои строки: правку владельца, агента и перенесённую оплату не трогает.
REBUILT_BY = "rule"


@dataclass(frozen=True)
class Slot:
    slot: str
    due_on: date | None
    due_text: str | None
    due_latest: date | None
    amount: Decimal | None
    amount_is_estimate: bool

    @property
    def sort_day(self) -> date:
        return self.due_on or self.due_latest  # type: ignore[return-value]


@dataclass(frozen=True)
class Existing:
    id: int
    slot: Slot
    status: str
    generated_by: str


@dataclass(frozen=True)
class Merge:
    insert: list[tuple[Slot, str]]
    update: list[tuple[int, Slot, str]]
    cancel: list[int]

    @property
    def empty(self) -> bool:
        return not (self.insert or self.update or self.cancel)


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def add_months(key: str, offset: int) -> str:
    year, month = map(int, key.split("-"))
    year, index = divmod(year * 12 + month - 1 + offset, 12)
    return f"{year:04d}-{index + 1:02d}"


def due_day(key: str, day: int) -> date:
    """День 31 в коротком месяце — последний день месяца, как в календаре (ledger)."""
    year, month = map(int, key.split("-"))
    return date(year, month, min(day, monthrange(year, month)[1]))


def floating_text(latest: date) -> str:
    return f"крайний срок {latest:%d.%m.%Y}"


def status_for(day: date, today: date) -> str:
    return "overdue" if day < today else "due" if day == today else "planned"


def _amount(value: Any) -> Decimal | None:
    return None if value in (None, "") else Decimal(str(value))


def _once(schedule: dict[str, Any], amount: Decimal | None, estimate: bool) -> list[Slot]:
    if schedule.get("due_on"):
        if schedule.get("due_earliest"):
            raise ValueError("точная дата и окно срока несовместимы")
        return [Slot("once", date.fromisoformat(schedule["due_on"]), None, None, amount, estimate)]
    latest = date.fromisoformat(schedule["due_latest"])
    if schedule.get("due_earliest") and date.fromisoformat(schedule["due_earliest"]) > latest:
        raise ValueError("начало окна позже крайнего срока")
    return [Slot("once", None, schedule.get("due_text") or floating_text(latest), latest, amount, estimate)]


def _monthly(schedule: dict[str, Any], amount: Decimal | None, estimate: bool, left: Decimal | None,
             today: date, horizon: int, skip: frozenset[str]) -> list[Slot]:
    monthly_window = schedule.get("window") == "month"
    if monthly_window and schedule.get("day") is not None:
        raise ValueError("выберите день платежа или окно месяца")
    day = 31 if monthly_window else int(schedule["day"])
    if not 1 <= day <= 31:
        raise ValueError("день платежа вне 1..31")
    end = add_months(month_key(today), horizon)
    if schedule.get("until") and schedule["until"] < end:
        end = schedule["until"]
    slots, key = [], schedule["start"]
    while key <= end:
        if key not in skip:
            value = amount
            if left is not None:
                if left <= 0:
                    break
                # Последний платёж долга — остаток, а не полная сумма периода.
                value = left if value is None or value > left else value
                left -= value
            due = due_day(key, day)
            slots.append(Slot(key, None, f"в течение {key}", due, value, estimate) if monthly_window
                         else Slot(key, due, None, None, value, estimate))
        key = add_months(key, 1)
    return slots


def desired(schedule: dict[str, Any] | None, left: Decimal | None, today: date, *,
            horizon: int = HORIZON_MONTHS, skip: frozenset[str] = frozenset()) -> list[Slot]:
    """Места плана по правилу; `skip` — места, занятые оплатой или правкой; `left` — сколько ещё распределить."""
    if not schedule:
        return []
    amount, estimate = _amount(schedule.get("amount")), bool(schedule.get("estimate"))
    period = schedule.get("period")
    if period == "once":
        if "once" in skip or (left is not None and left <= 0):
            return []
        if left is not None:
            amount = left if amount is None or amount > left else amount
        return _once(schedule, amount, estimate)
    if period == "monthly":
        return _monthly(schedule, amount, estimate, left, today, horizon, skip)
    raise ValueError(f"неизвестный период плана: {period!r}")


def merge(existing: list[Existing], want: list[Slot], today: date) -> Merge:
    """Что сделать с планом, чтобы он совпал с правилом. Повтор на результате даёт пустой Merge."""
    by_slot = {item.slot.slot: item for item in existing}
    wanted = {slot.slot for slot in want}
    insert, update = [], []
    for slot in want:
        status = status_for(slot.sort_day, today)
        item = by_slot.get(slot.slot)
        if item is None:
            insert.append((slot, status))
        elif (item.generated_by == REBUILT_BY and item.status in (*OPEN, "cancelled")
              and (item.slot, item.status) != (slot, status)):
            update.append((item.id, slot, status))
    cancel = [item.id for item in existing
              if item.slot.slot not in wanted and item.generated_by == REBUILT_BY and item.status in OPEN]
    return Merge(insert, update, cancel)
