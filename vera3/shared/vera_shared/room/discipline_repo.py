"""SQL дисциплины O1: карточки-кандидаты, якорь попытки, сделанные шаги, запись шага."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_discipline import OfficeDisciplineLogRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

#: события сторожа и дисциплины — не попытка исполнителя и не сдвигают якорь
NOT_ATTEMPTS = ("watchdog_action", "lease_expired")
#: open ждёт исполнителя только при включённом подборе; иначе у карточки своя причина ожидания
WATCHED = or_(RoomTaskRow.status.in_(("in_progress", "blocked")),
              (RoomTaskRow.status == "open") & RoomTaskRow.auto_pickup.is_(True))


async def candidate_ids(s: AsyncSession) -> list[tuple[str, str]]:
    rows = await s.execute(select(RoomTaskRow.room, RoomTaskRow.task_id).where(WATCHED))
    return [(r.room, r.task_id) for r in rows]


async def last_attempt_at(s: AsyncSession, room: str, task_id: str) -> datetime | None:
    ev, task = RoomTaskEventRow, RoomTaskRow
    written = await s.scalar(select(func.max(ev.at)).where(
        ev.room == room, ev.task_id == task_id, ev.kind.not_in(NOT_ATTEMPTS)))
    seen = await s.scalar(select(task.holder_seen_at).where(
        task.room == room, task.task_id == task_id))
    return max(filter(None, (written, seen)), default=None)


async def done_steps(s: AsyncSession, room: str, task_id: str, rule: str,
                     anchor: datetime, mode: str) -> dict[str, datetime]:
    """Шаги только этого режима и когда сделаны: теневые записи не подавляют боевые."""
    log = OfficeDisciplineLogRow
    rows = await s.execute(select(log.step, log.decided_at).where(
        log.room == room, log.task_id == task_id, log.rule == rule,
        log.anchor == anchor, log.mode == mode))
    return {r.step: r.decided_at for r in rows}


async def record_step(s: AsyncSession, **values: Any) -> bool:
    """False — этот шаг для якоря уже записал другой проход."""
    try:
        async with s.begin_nested():
            s.add(OfficeDisciplineLogRow(**values))
    except IntegrityError:
        return False
    return True
