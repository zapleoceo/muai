"""Замок между записью фактов и слиянием карточек: слияние меняет `fact_id`, пока запись его читает.

Держится до конца транзакции. Берётся до строк событий и фактов: обратный порядок дал бы взаимную блокировку.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_graph import EntityRow
from vera_shared.knowledge.entity_keys import entity_of
from vera_shared.knowledge.facts import Fact

FACTS_LOCK_KEY = 7_340_143


async def lock_fact_writes(s: AsyncSession) -> None:
    """Общий: записи друг другу не мешают, слияние ждёт."""
    await _lock(s, "pg_advisory_xact_lock_shared")


async def lock_fact_moves(s: AsyncSession) -> None:
    await _lock(s, "pg_advisory_xact_lock")


async def _lock(s: AsyncSession, function: str) -> None:
    if s.get_bind().dialect.name == "postgresql":
        await s.execute(text(f"SELECT {function}(:key)"), {"key": FACTS_LOCK_KEY})


async def cards_exist(s: AsyncSession, facts: Iterable[Fact]) -> bool:
    """Карточку темы или автора могли влить в другую, пока факт разбирали. Замок держит вызывающий."""
    ids = {entity_of(key) for fact in facts for key in (fact.entity_id, fact.author)} - {None}
    return not ids or set(await s.scalars(select(EntityRow.id).where(EntityRow.id.in_(ids)))) == ids
