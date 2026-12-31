"""SQL ленты рабочего стола: события комнаты Офиса и их карточки, только чтение."""
from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from datetime import datetime

from sqlalchemy import Row, case, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

EventRow = tuple[int, datetime, str, str, str | None, str | None, str | None]


# Ленте из 35 строк почти всегда хватает первой страницы. Дальше страницы растут, чтобы и журнал
# из одних рабочих карточек читался за несколько запросов.
PAGE, MAX_PAGE = 128, 4096


async def cards(db: AsyncSession, room: str, task_ids: Collection[str]) -> Sequence[Row]:
    """Только поля, по которым считается область, и заголовок."""
    return (await db.execute(select(Task.task_id, Task.title, Task.project, Task.refs, Task.paths)
                             .where(Task.room == room, Task.task_id.in_(task_ids)))).all()


async def event_pages(db: AsyncSession, room: str, kinds: Collection[str]) -> AsyncIterator[list[EventRow]]:
    """Журнал комнаты страницами, новые первыми; текст есть у отчётов о работе и отправок наружу."""
    query = (select(Event.id, Event.at, Event.kind, Event.task_id, Event.agent, Event.session,
                    case((or_(Event.kind == "progress",
                              Event.data["send"]["step"].as_string().is_not(None)), Event.text)))
             .where(Event.room == room, Event.kind.in_(tuple(kinds)))
             .order_by(Event.at.desc(), Event.id.desc()))
    size, after = PAGE, None
    while True:
        page = query if after is None else query.where(tuple_(Event.at, Event.id) < after)
        rows = [tuple(row) for row in await db.execute(page.limit(size))]
        if rows:
            yield rows
        if len(rows) < size:
            return
        after, size = tuple_(rows[-1][1], rows[-1][0]), min(size * 2, MAX_PAGE)
