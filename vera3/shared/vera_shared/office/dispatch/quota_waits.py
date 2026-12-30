"""Read historical local quota waits and close any still-open interval after removal."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.retry_repo import NO_QUOTA
from vera_shared.office.dispatch.waits_repo import Pauses
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

#: the period goes on, whoever compares it with the present cuts it
OPEN = datetime.max
OVER = "Запас подписки больше не причина ожидания."


async def periods(s: AsyncSession, room: str, task_id: str) -> Pauses:
    ev = RoomTaskEventRow
    found: list[tuple[datetime, datetime]] = []
    since: datetime | None = None
    for at, data in await s.execute(select(ev.at, ev.data).where(
            ev.room == room, ev.task_id == task_id, or_(ev.kind.in_(("offer_sent", "claimed")), and_(
                ev.kind == "watchdog_action", ev.data["action"].as_string() == NO_QUOTA))).order_by(ev.id)):
        starts = (data or {}).get("action") == NO_QUOTA and data.get("waits", False)
        if starts:
            since = since or at
        elif since:
            found.append((since, at))
            since = None
    return (*found, (since, OPEN)) if since else tuple(found)


async def is_open(s: AsyncSession, room: str, task_id: str) -> bool:
    past = await periods(s, room, task_id)
    return bool(past) and past[-1][1] == OPEN


async def close(s: AsyncSession, row: RoomTaskRow) -> None:
    """Only a change is written, not every pass."""
    if await is_open(s, row.room, row.task_id):
        await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action", source_kind=SERVICE,
                           fencing_token=row.fencing_token, text=OVER,
                           data={"action": NO_QUOTA, "waits": False})
