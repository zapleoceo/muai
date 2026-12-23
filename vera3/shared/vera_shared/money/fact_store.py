"""Запись денежных фактов в `event_money` (миграция 098). Идемпотентно."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Numeric, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.money.facts import Fact

_INSERT = text(
    "INSERT INTO event_money (event_id, amount, currency, occurred_at, origin, excerpt) "
    "VALUES (:event_id, :amount, :currency, :occurred_at, :origin, :excerpt) "
    "ON CONFLICT (event_id, amount, currency, origin) DO NOTHING"
).bindparams(bindparam("amount", type_=Numeric(20, 2)))


async def save_facts(s: AsyncSession, event_id: int, occurred_at: datetime,
                     facts: list[Fact]) -> int:
    """Сколько новых строк добавлено; повторный вызов с теми же фактами вернёт 0."""
    added = 0
    for f in facts:
        res = await s.execute(_INSERT, {
            "event_id": event_id, "amount": f.amount, "currency": f.currency,
            "occurred_at": occurred_at, "origin": f.origin, "excerpt": f.excerpt})
        added += res.rowcount or 0
    return added
