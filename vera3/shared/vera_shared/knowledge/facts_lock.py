"""Замок между записью фактов и слиянием карточек: слияние меняет `fact_id`, пока запись его читает.

Держится до конца транзакции. Берётся первым, до строк графа, событий и фактов: иначе возможна взаимная
блокировка.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FACTS_LOCK_KEY = 7_340_143


async def lock_fact_writes(s: AsyncSession) -> None:
    """Общий: записи друг другу не мешают, слияние ждёт."""
    await _lock(s, "pg_advisory_xact_lock_shared")


async def lock_fact_moves(s: AsyncSession) -> None:
    await _lock(s, "pg_advisory_xact_lock")


async def _lock(s: AsyncSession, function: str) -> None:
    if s.get_bind().dialect.name == "postgresql":
        await s.execute(text(f"SELECT {function}(:key)"), {"key": FACTS_LOCK_KEY})
