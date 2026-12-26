"""Списки задач комнаты с вниманием: очередь и карточки одного держателя."""
from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.privacy import visible
from vera_shared.room.queue_filters import _no_live_lease, _not_waiting
from vera_shared.room.task_attention import tasks_with_attention
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

Queue = Literal["open", "unclaimed"]


async def list_tasks(*, room: str, status: str | None, limit: int,
                     queue: Queue | None = None) -> list[dict[str, Any]]:
    """queue=open — все незавершённые; queue=unclaimed — незавершённые без живой аренды и без ожидания."""
    now = utc_naive_now()
    q = select(RoomTaskRow).where(RoomTaskRow.room == room, visible(RoomTaskRow.room, RoomTaskRow.task_id))
    if status is not None:
        q = q.where(RoomTaskRow.status == status)
    if queue is not None:
        q = q.where(RoomTaskRow.status.notin_(FINAL_STATUSES))
    if queue == "unclaimed":
        q = q.where(_no_live_lease(now), _not_waiting(now))
    async with get_session() as s:
        rows = (await s.execute(q.order_by(RoomTaskRow.updated_at.desc()).limit(limit))
                ).scalars().all()
        return await tasks_with_attention(s, list(rows), now)


async def held_by(*, room: str, agent: str, limit: int = 50) -> list[dict[str, Any]]:
    """Незавершённые задачи, где agent записан держателем (в т.ч. с истёкшей арендой)."""
    q = select(RoomTaskRow).where(RoomTaskRow.room == room, RoomTaskRow.lease_holder == agent,
                                  RoomTaskRow.status.notin_(FINAL_STATUSES),
                                  visible(RoomTaskRow.room, RoomTaskRow.task_id)).limit(limit)
    async with get_session() as s:
        rows = (await s.execute(q)).scalars().all()
        return await tasks_with_attention(s, list(rows), utc_naive_now())
