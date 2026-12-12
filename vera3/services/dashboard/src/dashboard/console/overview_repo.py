"""SQL сводки, только чтение. Группировка — в Python: запросы одинаковы для SQLite и Postgres."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

WORK_KINDS = ("claimed", "progress", "done", "released", "handoff_accept", "question")
FINAL = ("done", "cancelled")


async def created_since(s: AsyncSession, since: datetime) -> list[datetime]:
    q = select(RoomTaskRow.created_at).where(RoomTaskRow.created_at >= since)
    return list((await s.execute(q)).scalars().all())


async def done_since(s: AsyncSession, since: datetime) -> list[tuple[str | None, datetime]]:
    q = (select(RoomTaskEventRow.agent, RoomTaskEventRow.at)
         .where(RoomTaskEventRow.kind == "done", RoomTaskEventRow.at >= since))
    return list((await s.execute(q)).all())


async def open_projects(s: AsyncSession) -> list[str | None]:
    q = select(RoomTaskRow.project).where(RoomTaskRow.status.notin_(FINAL))
    return list((await s.execute(q)).scalars().all())


async def work_events(s: AsyncSession, since: datetime) -> list[tuple[str, datetime]]:
    """Реальная работа без продлений аренды: heartbeat не считается."""
    q = (select(RoomTaskEventRow.agent, RoomTaskEventRow.at)
         .where(RoomTaskEventRow.kind.in_(WORK_KINDS), RoomTaskEventRow.at >= since,
                RoomTaskEventRow.agent.is_not(None)))
    return list((await s.execute(q)).all())


async def last_seen(s: AsyncSession, since: datetime) -> dict[str, datetime]:
    q = (select(RoomTaskEventRow.agent, func.max(RoomTaskEventRow.at))
         .where(RoomTaskEventRow.at >= since, RoomTaskEventRow.agent.is_not(None))
         .group_by(RoomTaskEventRow.agent))
    return dict((await s.execute(q)).all())
