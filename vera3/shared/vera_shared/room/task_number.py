"""Public task number shared by the card and Telegram, independent of closure attempts."""
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event


async def task_number(db: AsyncSession, room: str, task_id: str) -> int | None:
    return await db.scalar(select(func.min(Event.id)).where(Event.room == room, Event.task_id == task_id))
