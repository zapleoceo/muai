"""Отметка облачного запуска карточки и её срок: нужна и запуску, и воротам аренды."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event

KIND = "office_cloud_pickup"
DEADLINE = timedelta(minutes=10)


def due_at(mark: Item) -> datetime:
    return datetime.fromisoformat(mark.body["at"]) + DEADLINE


async def taken(s: AsyncSession, mark: Item, by: datetime | None = None) -> bool:
    """Карточку после запуска взяли, кто угодно; `by` — не позже этого времени."""
    query = select(Event.id).where(
        Event.room == mark.body["room"], Event.task_id == mark.id, Event.kind == "claimed",
        Event.id > mark.body["event_id"])
    if by is not None:
        query = query.where(Event.at <= by)
    return await s.scalar(query.limit(1)) is not None


async def launch_late(s: AsyncSession, room: str, task_id: str, now: datetime) -> bool:
    """Срок запуска вышел, а карточку за него никто не взял: опоздавшей сессии её не дают."""
    mark = await s.get(Item, (KIND, task_id))
    if mark is None or mark.body["room"] != room or now < due_at(mark):
        return False
    return not await taken(s, mark, by=due_at(mark))
