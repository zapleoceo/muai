"""SQL страницы `/tasks`: строки задач и журнал событий, только чтение."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

CLOSED_LIMIT = 500
EVENTS_LIMIT = 200
GANTT_EVENTS_LIMIT = 20000


async def all_tasks(s: AsyncSession, *, archive_filter=True) -> list[RoomTaskRow]:
    # Ограничиваем только архив. Задачу нельзя вытеснить из очереди потоком закрытий.
    t = RoomTaskRow
    closed = t.status.in_(("done", "cancelled"))
    order = (t.updated_at.desc(), t.room, t.task_id)
    archive = select(t.room, t.task_id).where(closed, archive_filter).order_by(*order).limit(CLOSED_LIMIT)
    q = select(t).where(or_(~closed, tuple_(t.room, t.task_id).in_(archive))).order_by(*order)
    return list((await s.execute(q)).scalars().all())


async def recent_done_rows(s: AsyncSession, since: datetime, *, predicate=True) -> list[RoomTaskRow]:
    # Terminal attention uses updated_at for its state_since.
    t = RoomTaskRow
    q = select(t).where(t.status == "done", t.updated_at >= since, predicate)
    return list((await s.execute(q)).scalars().all())


async def board_rows(s: AsyncSession, since: datetime) -> list[RoomTaskRow]:
    t = RoomTaskRow
    # Только недавнее завершение может ещё показывать результат как ожидающий доставки.
    q = select(t).where(or_(t.status.notin_(("done", "cancelled")),
                            and_(t.status == "done", t.updated_at >= since)))
    return list(await s.scalars(q))


async def count_completed(s: AsyncSession, *, predicate=True) -> int:
    return (await s.scalar(select(func.count()).select_from(RoomTaskRow)
                           .where(RoomTaskRow.status == "done", predicate))) or 0


async def completed_rows(s: AsyncSession, before: tuple[datetime, str, str] | None,
                         limit: int, *, predicate=True) -> list[RoomTaskRow]:
    t = RoomTaskRow
    q = select(t).where(t.status == "done", predicate)
    if before is not None:
        at, room, task_id = before
        q = q.where(or_(t.updated_at < at,
                        and_(t.updated_at == at, tuple_(t.room, t.task_id) > (room, task_id))))
    return list(await s.scalars(q.order_by(t.updated_at.desc(), t.room, t.task_id).limit(limit)))


async def tasks_by_keys(s: AsyncSession, keys: list[tuple[str, str]]) -> list[RoomTaskRow]:
    if not keys:
        return []
    t = RoomTaskRow
    return list((await s.execute(select(t).where(tuple_(t.room, t.task_id).in_(keys)))).scalars().all())


async def one_task(s: AsyncSession, room: str, task_id: str) -> RoomTaskRow | None:
    return await s.get(RoomTaskRow, (room, task_id))


def _story(room: str, task_id: str) -> tuple[ColumnElement[bool], ...]:
    # The console hides heartbeats. They must not displace a recent proposal or receipt.
    event = RoomTaskEventRow
    return event.room == room, event.task_id == task_id, event.kind != "heartbeat"


async def story_page(s: AsyncSession, room: str, task_id: str, *, limit: int = EVENTS_LIMIT,
                     before_id: int | None = None) -> list[RoomTaskEventRow]:
    """The latest journal lines older than `before_id`, oldest first."""
    event = RoomTaskEventRow
    q = select(event).where(*_story(room, task_id))
    if before_id is not None:
        q = q.where(event.id < before_id)
    return list(reversed((await s.execute(q.order_by(event.id.desc()).limit(limit))).scalars().all()))


async def story_size(s: AsyncSession, room: str, task_id: str) -> int:
    return await s.scalar(select(func.count()).select_from(RoomTaskEventRow).where(*_story(room, task_id))) or 0


async def task_events(s: AsyncSession, room: str, task_id: str, *,
                      recent_story: bool = False) -> list[RoomTaskEventRow]:
    if recent_story:
        return await story_page(s, room, task_id)
    event = RoomTaskEventRow
    q = select(event).where(event.room == room, event.task_id == task_id)
    return list((await s.execute(q.order_by(event.id).limit(EVENTS_LIMIT))).scalars().all())


async def events_of_tasks(s: AsyncSession, keys: list[tuple[str, str]]) -> list[RoomTaskEventRow]:
    """События набора задач по id; пары (room, task_id) сверяются уже в Python."""
    if not keys:
        return []
    q = (select(RoomTaskEventRow)
         .where(RoomTaskEventRow.task_id.in_({k[1] for k in keys}))
         .order_by(RoomTaskEventRow.id).limit(GANTT_EVENTS_LIMIT))
    wanted = set(keys)
    return [e for e in (await s.execute(q)).scalars().all() if (e.room, e.task_id) in wanted]


async def closed_times(s: AsyncSession, keys: list[tuple[str, str]]) -> dict[tuple[str, str], datetime]:
    """Когда задачу закрыли — по событию `done` в журнале: `updated_at` строки меняют
    и поздние правки метаданных, а журнал только дополняется."""
    if not keys:
        return {}
    event = RoomTaskEventRow
    q = (select(event.room, event.task_id, func.max(event.at))
         .where(event.kind == "done", event.task_id.in_({t for _, t in keys}))
         .group_by(event.room, event.task_id))
    wanted = set(keys)
    return {(room, task): at for room, task, at in (await s.execute(q)).all()
            if (room, task) in wanted}
