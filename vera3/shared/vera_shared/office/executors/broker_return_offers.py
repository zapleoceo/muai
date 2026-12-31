"""Получатели офера: сданную работу серверные исполнители не получают, красный CI ждёт автора."""
from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.timeutil import utc_naive_now


async def without_brokers(s: AsyncSession, task: RoomTaskRow, ranked: tuple[str, ...]) -> tuple[str, ...]:
    """Кому можно предложить карточку: сданную работу серверные исполнители не получают."""
    past = await pickup_returns(s, task.room, task.task_id)
    author = past.kept_for(utc_naive_now())
    if not past.submitted and author is None:
        return ranked
    ex = OfficeExecutorRow
    candidates = dict((await s.execute(select(ex.executor_id, ex.principal).where(
        ex.executor_id.in_(ranked), or_(ex.principal.startswith(BROKER_PREFIX), ex.principal == author)))).all())
    if not past.submitted and author is not None:
        preferred = tuple(one for one in ranked if candidates.get(one) == author)
        if preferred or author.startswith(BROKER_PREFIX):
            return preferred or ranked
    return tuple(one for one in ranked if not candidates.get(one, "").startswith(BROKER_PREFIX))
