"""SQL каталога присутствия тени: последняя активность агента в комнате, его живые аренды
и проекты, куда его пускает текущая версия допуска."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_routing import OfficeProjectGrantRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow


async def last_seen(s: AsyncSession, room: str, agents: frozenset[str],
                    since: datetime) -> dict[str, datetime]:
    said = await s.execute(select(RoomMessageRow.from_agent, func.max(RoomMessageRow.created_at))
                           .where(RoomMessageRow.room == room,
                                  RoomMessageRow.from_agent.in_(agents),
                                  RoomMessageRow.created_at >= since)
                           .group_by(RoomMessageRow.from_agent))
    acted = await s.execute(select(RoomTaskEventRow.agent, func.max(RoomTaskEventRow.at))
                            .where(RoomTaskEventRow.room == room,
                                   RoomTaskEventRow.agent.in_(agents),
                                   RoomTaskEventRow.at >= since)
                            .group_by(RoomTaskEventRow.agent))
    seen: dict[str, datetime] = {}
    for agent, at in [*said.all(), *acted.all()]:
        if agent is not None and at is not None and (agent not in seen or at > seen[agent]):
            seen[agent] = at
    return seen


async def live_leases(s: AsyncSession, room: str, agents: frozenset[str],
                      now: datetime) -> dict[str, int]:
    rows = await s.execute(select(RoomTaskRow.lease_holder, func.count())
                           .where(RoomTaskRow.room == room,
                                  RoomTaskRow.lease_holder.in_(agents),
                                  RoomTaskRow.lease_until > now)
                           .group_by(RoomTaskRow.lease_holder))
    return {agent: count for agent, count in rows.all() if agent is not None}


async def granted_projects(s: AsyncSession, room: str) -> dict[str, frozenset[str]]:
    """Проект → принципалы его текущей (последней) версии допуска."""
    latest = (select(OfficeProjectGrantRow.project,
                     func.max(OfficeProjectGrantRow.version).label("version"))
              .where(OfficeProjectGrantRow.room == room)
              .group_by(OfficeProjectGrantRow.project).subquery())
    rows = await s.execute(select(OfficeProjectGrantRow.project, OfficeProjectGrantRow.principals)
                           .join(latest, (OfficeProjectGrantRow.project == latest.c.project)
                                 & (OfficeProjectGrantRow.version == latest.c.version))
                           .where(OfficeProjectGrantRow.room == room))
    return {project: frozenset(principals or []) for project, principals in rows.all()}
