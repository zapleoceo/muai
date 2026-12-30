"""Public task number shared by the card and Telegram, independent of closure attempts."""
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event


async def task_number(db: AsyncSession, room: str, task_id: str) -> int | None:
    return await db.scalar(select(func.min(Event.id)).where(Event.room == room, Event.task_id == task_id))


async def task_numbers(db: AsyncSession, keys: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """The same first event as on the detail page, batched for the visible tasks."""
    result = {}
    for start in range(0, len(keys), 400):
        rows = await db.execute(
            select(Event.room, Event.task_id, func.min(Event.id))
            .where(tuple_(Event.room, Event.task_id).in_(keys[start:start + 400]))
            .group_by(Event.room, Event.task_id)
        )
        result.update({(room, key): number for room, key, number in rows})
    return result
