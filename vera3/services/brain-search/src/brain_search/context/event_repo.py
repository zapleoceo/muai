"""SQL контекста события: переписка до него, автор, недавнее с автором, карточки."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow
from vera_shared.events.neighbours import chat_scope, side_query, visible
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.links.model import AUTHOR, PRESENCE_ROLES

#: Последние связи человека берутся по индексу (entity_id, role, event_id DESC) на
#: каждую роль отдельно: общий запрос с сортировкой по времени шёл 1,2 с (T0).
_RECENT_PER_ROLE = 20


@dataclass(frozen=True)
class Person:
    entity_id: int
    name: str


async def load_event(s: AsyncSession, event_id: int) -> EventRow | None:
    """Скрытое событие — как отсутствующее: та же видимость, что у /search."""
    row = await s.get(EventRow, event_id)
    return None if row is None or row.triage_status == HIDDEN_STATUS else row


async def thread_before(s: AsyncSession, hit: EventRow, size: int) -> list[EventRow]:
    """Переписка до события по времени, старые первыми; без чата — пусто."""
    scope = chat_scope(hit.source, hit.metadata_ or {})
    if scope is None or size <= 0:
        return []
    rows = (await s.scalars(side_query([*scope], hit, size, after=False))).all()
    return list(reversed(rows))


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


async def recent_with(s: AsyncSession, entity_id: int, hit: EventRow,
                      limit: int) -> list[EventRow]:
    """Последние видимые события с человеком до данного, новые первыми."""
    ids: set[int] = set()
    for role in PRESENCE_ROLES:
        ids.update((await s.scalars(text(
            "SELECT event_id FROM event_entities WHERE entity_id = :ent AND role = :role "
            "AND scope_ok AND event_id <> :ev ORDER BY event_id DESC LIMIT :lim"),
            {"ent": entity_id, "role": role, "ev": hit.id, "lim": _RECENT_PER_ROLE})).all())
    if not ids:
        return []
    rows = await s.scalars(
        select(EventRow).where(EventRow.id.in_(ids), EventRow.occurred_at <= hit.occurred_at,
                               *visible(hit, same_account=False))
        .order_by(EventRow.occurred_at.desc()).limit(limit))
    return list(rows.all())


async def open_tasks(s: AsyncSession, event_id: int) -> list[str]:
    """Незакрытые карточки комнаты со ссылкой на событие (refs kind=event)."""
    rows = await s.execute(text(
        "SELECT task_id FROM room_tasks WHERE status IN ('open', 'in_progress', 'blocked') AND ("
        "refs @> CAST(:as_str AS jsonb) OR refs @> CAST(:as_int AS jsonb)) "
        "ORDER BY updated_at DESC LIMIT 20").bindparams(
            as_str=f'[{{"kind": "event", "ref": "{event_id}"}}]',
            as_int=f'[{{"kind": "event", "ref": {event_id}}}]'))
    return [r[0] for r in rows]


def iso(at: datetime | None) -> str | None:
    return at.isoformat() if at else None
