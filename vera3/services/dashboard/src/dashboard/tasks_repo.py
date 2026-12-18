"""SQL страницы `/tasks`: строки задач и журнал событий, только чтение."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

CLOSED_LIMIT = 500
EVENTS_LIMIT = 200
GANTT_EVENTS_LIMIT = 20000


async def all_tasks(s: AsyncSession) -> list[RoomTaskRow]:
    # Ограничиваем только архив. Задачу нельзя вытеснить из очереди потоком закрытий.
    t = RoomTaskRow
    closed = t.status.in_(("done", "cancelled"))
    order = (t.updated_at.desc(), t.room, t.task_id)
    archive = select(t.room, t.task_id).where(closed).order_by(*order).limit(CLOSED_LIMIT)
    q = select(t).where(or_(~closed, tuple_(t.room, t.task_id).in_(archive))).order_by(*order)
    return list((await s.execute(q)).scalars().all())


async def board_rows(s: AsyncSession, since: datetime) -> tuple[list[RoomTaskRow], list[RoomTaskRow]]:
    """Одно чтение на доску: очередь (`all_tasks`) и закрытые с `since` (окно закрытий за сутки).

    Порядок тот же, что у `all_tasks`. Закрытая строка, не попавшая в архив, стоит после
    `CLOSED_LIMIT` архивных, поэтому архив — первые `CLOSED_LIMIT` закрытых строк ответа."""
    t = RoomTaskRow
    closed = t.status.in_(("done", "cancelled"))
    order = (t.updated_at.desc(), t.room, t.task_id)
    archive = select(t.room, t.task_id).where(closed).order_by(*order).limit(CLOSED_LIMIT)
    recent = and_(t.status == "done", t.updated_at >= since)
    q = select(t).where(or_(~closed, tuple_(t.room, t.task_id).in_(archive), recent)).order_by(*order)
    rows = list((await s.execute(q)).scalars().all())
    queue, done, seen_closed = [], [], 0
    for row in rows:
        is_closed = row.status in ("done", "cancelled")
        if not is_closed or seen_closed < CLOSED_LIMIT:
            queue.append(row)
        seen_closed += is_closed
        if row.status == "done" and row.updated_at >= since:
            done.append(row)
    return queue, done


async def one_task(s: AsyncSession, room: str, task_id: str) -> RoomTaskRow | None:
    return await s.get(RoomTaskRow, (room, task_id))


async def task_events(s: AsyncSession, room: str, task_id: str) -> list[RoomTaskEventRow]:
    q = (select(RoomTaskEventRow)
         .where(RoomTaskEventRow.room == room, RoomTaskEventRow.task_id == task_id)
         .order_by(RoomTaskEventRow.id).limit(EVENTS_LIMIT))
    return list((await s.execute(q)).scalars().all())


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
