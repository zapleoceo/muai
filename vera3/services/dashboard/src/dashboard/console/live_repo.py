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


async def events_after(s: AsyncSession, after: int, limit: int) -> list[tuple[int, str]]:
    """Пары (id, kind): вид нужен потоку, чтобы не будить экран событиями, которых не видно."""
    q = (select(RoomTaskEventRow.id, RoomTaskEventRow.kind, RoomTaskEventRow.data)
         .join(RoomTaskRow, _VISIBLE)
         .where(RoomTaskEventRow.id > after).order_by(RoomTaskEventRow.id).limit(limit))
    # продление аренды с правкой метаданных виден на доске: как в task_changes, это metadata_updated
    return [(int(i), "metadata_updated" if k == "heartbeat" and (d or {}).get("metadata_changed")
             else str(k)) for i, k, d in (await s.execute(q)).all()]
