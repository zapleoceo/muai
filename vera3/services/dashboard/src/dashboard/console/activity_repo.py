"""SQL ленты рабочего стола: карточки комнаты Офиса и их события, только чтение."""
from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from datetime import datetime

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

EventRow = tuple[int, datetime, str, str, str | None, str | None, str | None]


async def room_tasks(db: AsyncSession, room: str) -> list[Task]:
    """Только поля, по которым считается область, и заголовок."""
    query = (select(Task).options(load_only(Task.title, Task.project, Task.refs, Task.paths))
             .where(Task.room == room))
    return list((await db.execute(query)).scalars())


async def task_events(db: AsyncSession, room: str, task_ids: Collection[str],
                      kinds: Collection[str]) -> AsyncIterator[EventRow]:
    """События выбранных карточек, новые первыми; текст есть у отчётов о работе и отправок наружу."""
    query = (select(Event.id, Event.at, Event.kind, Event.task_id, Event.agent, Event.session,
                    case((or_(Event.kind == "progress",
                              Event.data["send"]["step"].as_string().is_not(None)), Event.text)))
             .where(Event.room == room, Event.task_id.in_(tuple(task_ids)), Event.kind.in_(tuple(kinds)))
             .order_by(Event.at.desc(), Event.id.desc())
             .execution_options(yield_per=64))
    rows = await db.stream(query)
    try:
        async for row in rows:
            yield tuple(row)
    finally:
        await rows.close()
