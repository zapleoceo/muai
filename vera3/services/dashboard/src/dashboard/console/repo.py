"""SQL пульта, только чтение."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.batch_stages import batch_now
from vera_shared.office.sla_repo import CAPTURE_KINDS
from vera_shared.office.sla_service import DISPATCHER_AGENT

SANDBOX_PROJECT = "sandbox"


async def live_leases(s: AsyncSession, now: datetime) -> list[tuple[RoomTaskRow, str | None]]:
    """Карточки в руках и пачка, в которой каждую выдали (без пачки None)."""
    q = (select(RoomTaskRow, batch_now(RoomTaskRow))
         .where(RoomTaskRow.lease_holder.is_not(None), RoomTaskRow.lease_until > now,
                RoomTaskRow.status.notin_(("done", "cancelled")))
         .order_by(RoomTaskRow.lease_holder, RoomTaskRow.task_id))
    return [(row, batch) for row, batch in await s.execute(q)]


async def recent_instances(s: AsyncSession, since: datetime) -> list[RoomLeaseInstanceRow]:
    q = (select(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.last_seen_at >= since)
         .order_by(RoomLeaseInstanceRow.last_seen_at.desc()).limit(100))
    return list((await s.execute(q)).scalars().all())


def _capture():
    return (RoomTaskEventRow.kind.in_(CAPTURE_KINDS)
            & (RoomTaskEventRow.agent != DISPATCHER_AGENT))


async def prior_claims(keys: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """Only an executor claim is proof that this is a return, not first delivery."""
    if not keys:
        return set()
    async with get_session() as db:
        rows = await db.execute(select(RoomTaskEventRow.room, RoomTaskEventRow.task_id).where(
            _capture(), tuple_(RoomTaskEventRow.room, RoomTaskEventRow.task_id).in_(keys)).distinct())
        return set(rows.tuples())


async def created_and_first_claim(
        s: AsyncSession, since: datetime) -> list[tuple[datetime, datetime | None]]:
    """Боевые задачи окна: без отменённых (дубли) и проекта Sandbox."""
    claims = (select(RoomTaskEventRow.room, RoomTaskEventRow.task_id,
                     func.min(RoomTaskEventRow.at).label("at"))
              # Задачи окна созданы не раньше since, значит и приняты не раньше: без этой
              # границы подзапрос сводил все захваты за всю историю журнала.
              .where(_capture(), RoomTaskEventRow.at >= since)
              .group_by(RoomTaskEventRow.room, RoomTaskEventRow.task_id).subquery())
    q = (select(RoomTaskRow.created_at, claims.c.at)
         .outerjoin(claims, (claims.c.room == RoomTaskRow.room)
                    & (claims.c.task_id == RoomTaskRow.task_id))
         .where(RoomTaskRow.created_at >= since, RoomTaskRow.status != "cancelled",
                func.lower(func.coalesce(RoomTaskRow.project, "")) != SANDBOX_PROJECT))
    return list((await s.execute(q)).all())
