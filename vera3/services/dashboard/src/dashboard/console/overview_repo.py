"""SQL сводки, только чтение. Группировка — в Python: запросы одинаковы для SQLite и Postgres."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow


async def created_since(s: AsyncSession, since: datetime) -> list[datetime]:
    q = select(RoomTaskRow.created_at).where(RoomTaskRow.created_at >= since)
    return list((await s.execute(q)).scalars().all())


async def done_since(s: AsyncSession, since: datetime) -> list[tuple[str | None, datetime]]:
    q = (select(RoomTaskEventRow.agent, RoomTaskEventRow.at)
         .where(RoomTaskEventRow.kind == "done", RoomTaskEventRow.at >= since))
    return list((await s.execute(q)).all())


async def last_seen(s: AsyncSession, since: datetime) -> dict[str, datetime]:
    q = (select(RoomTaskEventRow.agent, func.max(RoomTaskEventRow.at))
         .where(RoomTaskEventRow.at >= since, RoomTaskEventRow.agent.is_not(None))
         .group_by(RoomTaskEventRow.agent))
    return dict((await s.execute(q)).all())


async def writer_kinds(s: AsyncSession, since: datetime) -> dict[str, str]:
    """Последний явный род автора у каждого имени; имена только со строками до 076 — не здесь."""
    ev = RoomTaskEventRow
    q = (select(ev.agent, ev.source_kind, func.max(ev.id))
         .where(ev.at >= since, ev.agent.is_not(None), ev.source_kind.is_not(None))
         .group_by(ev.agent, ev.source_kind))
    latest: dict[str, tuple[int, str]] = {}
    for agent, kind, last_id in (await s.execute(q)).all():
        if agent not in latest or last_id > latest[agent][0]:
            latest[agent] = (last_id, kind)
    return {agent: kind for agent, (_, kind) in latest.items()}
