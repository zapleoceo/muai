"""Автор события и его связь с владельцем — для API контекста Веры (/context/event).

Сессию передаёт вызывающий: на ней уже стоит statement_timeout из дедлайна ответа.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.links.model import AUTHOR


@dataclass(frozen=True)
class Person:
    entity_id: int
    name: str


async def author_of(s: AsyncSession, event_id: int) -> Person | None:
    row = (await s.execute(text(
        "SELECT e.id, e.name FROM event_entities l JOIN entities e ON e.id = l.entity_id "
        "WHERE l.event_id = :ev AND l.role = :role AND l.scope_ok "
        "ORDER BY l.confidence DESC, e.id LIMIT 1"), {"ev": event_id, "role": AUTHOR})).first()
    return Person(row[0], row[1]) if row else None


async def role_to_owner(s: AsyncSession, entity_id: int, owner_id: int) -> str | None:
    """Самая уверенная текущая связь человека с владельцем: «client_of», «boss_of»…"""
    return (await s.execute(text(
        "SELECT predicate FROM relationships WHERE is_current AND ("
        "(subject_entity_id = :a AND object_entity_id = :o) OR "
        "(subject_entity_id = :o AND object_entity_id = :a)) "
        "ORDER BY confidence DESC, last_seen_at DESC LIMIT 1"),
        {"a": entity_id, "o": owner_id})).scalar_one_or_none()
