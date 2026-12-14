"""SQL теневого диспетчера: кандидаты, эпоха оферов, записанные раунды, запись решения."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow, OfficeTaskDispatchRow
from vera_shared.db.models_office_shadow_presence import OfficeDispatchShadowPresenceRow
from vera_shared.db.models_room import RoomTaskRow

START_EPOCH = 1
WAITING_STATUSES = ("open", "in_progress")  # blocked ждёт решения, не исполнителя
#: голосовые просьбы (help-<command_id>) ведёт сама Вера — их не маршрутизируют
VERA_OWNED_PREFIX = "help-"


@dataclass(frozen=True)
class Candidate:
    room: str
    task_id: str
    project: str | None
    created_at: datetime
    legacy_holder: str | None


async def candidates(s: AsyncSession, *, room: str, since: datetime, now: datetime,
                     dispatcher_agent: str, limit: int) -> list[Candidate]:
    """Ждущие задачи окна без исполнителя: свободные или у старого диспетчера; кроме
    голосовых просьб, которые ведёт Вера (VERA_OWNED_PREFIX)."""
    free = or_(RoomTaskRow.lease_holder.is_(None), RoomTaskRow.lease_until.is_(None),
               RoomTaskRow.lease_until <= now, RoomTaskRow.lease_holder == dispatcher_agent)
    rows = (await s.execute(select(RoomTaskRow).where(
        RoomTaskRow.room == room, RoomTaskRow.status.in_(WAITING_STATUSES),
        RoomTaskRow.created_at >= since, free,
        ~RoomTaskRow.task_id.startswith(VERA_OWNED_PREFIX, autoescape=True),
    ).order_by(RoomTaskRow.created_at).limit(limit))).scalars().all()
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


async def presence_rounds(s: AsyncSession, room: str, task_id: str, epoch: int) -> set[int]:
    row = OfficeDispatchShadowPresenceRow
    return set((await s.execute(select(row.round).where(
        row.room == room, row.task_id == task_id, row.offer_epoch == epoch))).scalars())


async def record_presence(s: AsyncSession, **values: Any) -> bool:
    """Вторая выборка тени (083); True — записано, False — раунд уже записан."""
    row = OfficeDispatchShadowPresenceRow
    result = await s.execute(pg_insert(row).values(**values).on_conflict_do_nothing(
        constraint="uq_office_dispatch_shadow_presence_round").returning(row.id))
    return result.first() is not None
