"""SQL теневого диспетчера: кандидаты, эпоха оферов, записанные раунды, запись решения."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow, OfficeTaskDispatchRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.schedule import ROUND_OFFSETS_S
from vera_shared.office.self_pickup import in_self_pickup

START_EPOCH = 1
WAITING_STATUSES = ("open", "in_progress")  # blocked ждёт решения, не исполнителя


@dataclass(frozen=True)
class Candidate:
    room: str
    task_id: str
    project: str | None
    created_at: datetime
    legacy_holder: str | None


async def candidates(s: AsyncSession, *, room: str, since: datetime, now: datetime,
                     dispatcher_agent: str, limit: int, shadow_due: bool = False) -> list[Candidate]:
    """Только в тени отсекаем до LIMIT задачи без пропущенных или новых раундов."""
    task = RoomTaskRow
    free = or_(task.lease_holder.is_(None), task.lease_until.is_(None),
               task.lease_until <= now, task.lease_holder == dispatcher_agent)
    query = select(task).where(
        task.room == room, task.status.in_(WAITING_STATUSES), task.created_at >= since, free,
    ).order_by(task.created_at)
    if shadow_due:
        dispatch, decision = OfficeTaskDispatchRow, OfficeDispatchShadowRow
        epoch = func.coalesce(dispatch.offer_epoch, START_EPOCH)
        thresholds = [(task.created_at <= now - timedelta(seconds=seconds), number)
                      for number, seconds in enumerate(ROUND_OFFSETS_S, 1)]
        due = case(*reversed(thresholds), else_=0)
        # Уникальный индекс (room, task_id, offer_epoch, round) покрывает подсчёт.
        # Более поздний раунд не должен скрыть пропуск в уже наступивших.
        recorded = select(func.count()).where(
            decision.room == task.room, decision.task_id == task.task_id,
            decision.offer_epoch == epoch, decision.round <= due,
        ).correlate(task, dispatch).scalar_subquery()
        query = query.outerjoin(dispatch, and_(
            dispatch.room == task.room, dispatch.task_id == task.task_id,
        )).where(recorded < due, ~in_self_pickup(task.project)).order_by(task.task_id)
    rows = (await s.execute(query.limit(limit))).scalars().all()
    return [Candidate(r.room, r.task_id, r.project, r.created_at,
                      r.lease_holder if r.lease_until and r.lease_until > now else None)
            for r in rows]


async def offer_epoch(s: AsyncSession, room: str, task_id: str) -> int:
    """Эпоха оферов только для чтения: строку office_task_dispatch создаёт боевой
    диспетчер (E4), тень — никогда; без строки — стартовая эпоха 1 (room #8721)."""
    epoch = (await s.execute(select(OfficeTaskDispatchRow.offer_epoch).where(
        OfficeTaskDispatchRow.room == room, OfficeTaskDispatchRow.task_id == task_id)
    )).scalar_one_or_none()
    return epoch or START_EPOCH


async def recorded_rounds(s: AsyncSession, room: str, task_id: str, epoch: int) -> set[int]:
    return set((await s.execute(select(OfficeDispatchShadowRow.round).where(
        OfficeDispatchShadowRow.room == room, OfficeDispatchShadowRow.task_id == task_id,
        OfficeDispatchShadowRow.offer_epoch == epoch))).scalars())


async def record(s: AsyncSession, **values: Any) -> bool:
    """True — записано; False — этот раунд уже записал другой проход."""
    result = await s.execute(pg_insert(OfficeDispatchShadowRow).values(**values)
                             .on_conflict_do_nothing(constraint="uq_office_dispatch_shadow_round")
                             .returning(OfficeDispatchShadowRow.id))
    return result.first() is not None
