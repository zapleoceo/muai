"""SQL живых обновлений: только номера событий журнала, без адресов и текста.

Видимость та же, что у очереди (`tasks_repo.all_tasks` читает `room_tasks`): событие
учитывается, только если его задача есть в `room_tasks`.
"""
from __future__ import annotations

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

_VISIBLE = and_(RoomTaskRow.room == RoomTaskEventRow.room,
                RoomTaskRow.task_id == RoomTaskEventRow.task_id)


async def last_event_id(s: AsyncSession) -> int:
    q = select(func.max(RoomTaskEventRow.id)).join(RoomTaskRow, _VISIBLE)
    return int((await s.execute(q)).scalar() or 0)


async def events_after(s: AsyncSession, after: int, limit: int) -> list[int]:
    q = (select(RoomTaskEventRow.id).join(RoomTaskRow, _VISIBLE)
         .where(RoomTaskEventRow.id > after).order_by(RoomTaskEventRow.id).limit(limit))
    return [int(i) for i in (await s.execute(q)).scalars().all()]
