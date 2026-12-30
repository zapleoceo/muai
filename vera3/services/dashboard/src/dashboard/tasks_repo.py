"""SQL страницы `/tasks`: строки задач и журнал событий, только чтение."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    and_,
    func,
    literal,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, with_expression
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.task_status import FINAL_STATUSES

CLOSED_LIMIT = 2000
EVENTS_LIMIT = 200


def _task_window(query: Select, archive_filter) -> Select:
    # Ограничиваем только архив. Задачу нельзя вытеснить из очереди потоком закрытий.
    t = RoomTaskRow
    closed = t.status.in_(FINAL_STATUSES)
    order = (t.updated_at.desc(), t.room, t.task_id)
    archive = (select(t.room, t.task_id).where(closed, archive_filter)
               .order_by(*order).limit(CLOSED_LIMIT).correlate(None))
    return query.where(or_(~closed, tuple_(t.room, t.task_id).in_(archive))).order_by(*order)


def _numbered_tasks() -> Select:
    """Read the first event via the (room, task_id, id) index in the task query itself."""
    task, event = RoomTaskRow, RoomTaskEventRow
    number = (select(func.min(event.id)).where(event.room == task.room, event.task_id == task.task_id)
              .correlate(task).scalar_subquery())
    return select(task).options(with_expression(task.public_number, number))


async def all_tasks(s: AsyncSession, *, archive_filter=True) -> list[RoomTaskRow]:
    q = _task_window(_numbered_tasks(), archive_filter)
    return list((await s.execute(q)).scalars().all())


async def inbox_rows(s: AsyncSession, *, archive_filter) -> Sequence[Row]:
    """One snapshot of open cards and the fields needed for closed counters and delivery."""
    t = RoomTaskRow
    active = aliased(t)
    q = (select(active, t.room, t.task_id, t.status, t.project, t.created_at, t.refs, t.paths, t.created_by)
         .select_from(t).outerjoin(active, and_(active.status.notin_(FINAL_STATUSES),
                                              active.room == t.room, active.task_id == t.task_id)))
    return (await s.execute(_task_window(q, archive_filter))).all()


async def recent_done_rows(s: AsyncSession, since: datetime, *, predicate=True) -> list[RoomTaskRow]:
    # Terminal attention uses updated_at for its state_since.
    t = RoomTaskRow
    q = _numbered_tasks().where(t.status == "done", t.updated_at >= since, predicate)
    return list((await s.execute(q)).scalars().all())


async def recent_done_fields(s: AsyncSession, since: datetime) -> Sequence[Row]:
    """Поля для области, доставки и времени завершения без текстов карточки."""
    t = RoomTaskRow
    q = (select(t.room, t.task_id, t.status, t.updated_at, t.created_by, t.project, t.refs, t.paths)
         .where(t.status == "done", t.updated_at >= since))
    return (await s.execute(q)).all()


def _on_board(since: datetime) -> ColumnElement[bool]:
    # Только недавнее завершение может ещё показывать результат как ожидающий доставки.
    t = RoomTaskRow
    return or_(t.status.notin_(FINAL_STATUSES), and_(t.status == "done", t.updated_at >= since))


def _in_archive() -> ColumnElement[bool]:
    """Последние CLOSED_LIMIT закрытых: фильтр экрана отбирает уже из них."""
    t = RoomTaskRow
    newest = (select(t.room, t.task_id).where(t.status.in_(FINAL_STATUSES))
              .order_by(t.updated_at.desc(), t.room, t.task_id).limit(CLOSED_LIMIT))
    return tuple_(t.room, t.task_id).in_(newest)


async def board_rows(s: AsyncSession, since: datetime, *, predicate=True) -> list[RoomTaskRow]:
    t = RoomTaskRow
    q = _numbered_tasks().where(_on_board(since), predicate).order_by(t.updated_at.desc(), t.room, t.task_id)
    return list(await s.scalars(q))


async def count_archive(s: AsyncSession, *, skip: Sequence[tuple[str, str]] = (), predicate=True) -> int:
    t = RoomTaskRow
    return (await s.scalar(select(func.count()).select_from(t).where(
        _in_archive(), tuple_(t.room, t.task_id).notin_(skip), predicate))) or 0


async def archive_rows(s: AsyncSession, now: datetime, since: datetime, limit: int, *,
                       predicate=True) -> list[RoomTaskRow]:
    """Начало архива в порядке очереди, без завершённых за окно `since`..`now`: они показаны выше."""
    t = RoomTaskRow
    fresh = and_(t.status == "done", t.updated_at.between(since, now))
    q = (_numbered_tasks().where(_in_archive(), ~fresh, predicate)
         .order_by(t.priority, func.coalesce(t.last_progress_at, t.updated_at).desc(),
                   t.updated_at.desc(), t.room, t.task_id).limit(limit))
    return list(await s.scalars(q))


async def project_names(s: AsyncSession) -> list[str]:
    return list(await s.scalars(select(RoomTaskRow.project).where(RoomTaskRow.project.is_not(None)).distinct()))


async def area_fields(s: AsyncSession, since: datetime, *, predicate=True) -> Sequence[Row]:
    """То, по чему `area_of` узнаёт область карточки, без её текстов."""
    t = RoomTaskRow
    q = (select(t.room, t.task_id, t.project, t.refs, t.paths)
         .where(or_(_on_board(since), _in_archive()), predicate))
    return (await s.execute(q)).all()


async def count_completed(s: AsyncSession, *, predicate=True) -> int:
    return (await s.scalar(select(func.count()).select_from(RoomTaskRow)
                           .where(RoomTaskRow.status == "done", predicate))) or 0


async def completed_rows(s: AsyncSession, before: tuple[datetime, str, str] | None,
                         limit: int, *, predicate=True) -> list[RoomTaskRow]:
    t = RoomTaskRow
    q = _numbered_tasks().where(t.status == "done", predicate)
    if before is not None:
        at, room, task_id = before
        q = q.where(or_(t.updated_at < at,
                        and_(t.updated_at == at, tuple_(t.room, t.task_id) > (room, task_id))))
    return list(await s.scalars(q.order_by(t.updated_at.desc(), t.room, t.task_id).limit(limit)))


async def tasks_by_keys(s: AsyncSession, keys: list[tuple[str, str]]) -> list[RoomTaskRow]:
    if not keys:
        return []
    t = RoomTaskRow
    return list((await s.execute(_numbered_tasks().where(tuple_(t.room, t.task_id).in_(keys)))).scalars().all())


async def one_task(s: AsyncSession, room: str, task_id: str) -> RoomTaskRow | None:
    return await s.get(RoomTaskRow, (room, task_id))


async def task_exists(s: AsyncSession, room: str, task_id: str) -> bool:
    t = RoomTaskRow
    return await s.scalar(select(literal(1)).where(t.room == room, t.task_id == task_id)) is not None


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
