"""Состояние исполнителей для экрана: реестр, аренды и сигнал программы сводятся в одну функцию `presence`."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal, pm_presence
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

#: Дольше этого без обращения и сигнала на связи не бывает никто: столько длится самый редкий опрос Комнаты.
HORIZON = timedelta(seconds=pm_presence.MAX_POLL_S + pm_presence.PULSE_TTL_S)


async def lease_ends(s: AsyncSession, now: datetime) -> dict[str, datetime]:
    """Конец самой долгой живой аренды каждого экземпляра."""
    bound = or_(
        and_(Task.holder_instance == Instance.instance_id, Task.holder_epoch == Instance.epoch),
        and_(Task.holder_instance.is_(None), Task.holder_session.is_not(None),
             Task.holder_session == Instance.client_info["session"].as_string()))
    query = (select(Instance.instance_id, func.max(Task.lease_until))
             .join(Task, and_(Task.lease_holder == Instance.principal, bound))
             .where(Task.room == office_room(), Task.lease_until > now).group_by(Instance.instance_id))
    return {row[0]: row[1] for row in await s.execute(query)}


def presence_now(inst_id: str, principal: str, epoch: int, info: dict | None, seen: datetime,
                 reg: Reg | None, leases: dict[str, datetime], now: datetime) -> pm_presence.Presence:
    """`reg` — запись реестра любой эпохи: отключение владельцем действует и после переподключения."""
    current = reg is not None and reg.epoch == epoch and reg.principal == principal
    status = reg.status if reg is not None and (current or reg.status == "disabled") else ""
    return pm_presence.presence(
        info or {}, epoch, status, max(seen, reg.last_seen_at) if current else seen, now,
        room=office_room(), lease_until=leases.get(inst_id), server=principal.startswith(BROKER_PREFIX))


async def presence_version(s: AsyncSession) -> str:
    """Отпечаток состояний: сдвигается и от сигнала, и от его пропажи, но не от каждого повтора."""
    now = utc_naive_now()
    cut = now - HORIZON
    leases = await lease_ends(s, now)
    rows = await s.execute(
        select(Instance.instance_id, Instance.principal, Instance.epoch, Instance.client_info,
               Instance.last_seen_at, Reg)
        .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
        .where(or_(Instance.last_seen_at >= cut, Reg.last_seen_at >= cut,
                   live_signal.beat_column() >= cut.isoformat()))
        .order_by(Instance.instance_id).execution_options(populate_existing=True))
    states = [(ident, state) for ident, principal, epoch, info, seen, reg in rows
              if (state := presence_now(ident, principal, epoch, info, seen, reg, leases, now).state)
              != pm_presence.OFFLINE]
    return hashlib.sha1(repr(states).encode()).hexdigest()[:16]
