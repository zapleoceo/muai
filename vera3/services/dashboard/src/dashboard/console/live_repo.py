"""SQL живых обновлений: только номера и адреса событий журнала, без текста."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow


async def last_event_id(s: AsyncSession) -> int:
    return int((await s.execute(select(func.max(RoomTaskEventRow.id)))).scalar() or 0)


async def events_after(s: AsyncSession, after: int, limit: int) -> list[tuple[int, str, str]]:
    q = (select(RoomTaskEventRow.id, RoomTaskEventRow.room, RoomTaskEventRow.task_id)
         .where(RoomTaskEventRow.id > after).order_by(RoomTaskEventRow.id).limit(limit))
    return [(int(i), room, task_id) for i, room, task_id in (await s.execute(q)).all()]
