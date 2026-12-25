"""Состояние исполнителей для экрана: реестр, аренды и сигнал программы сводятся в одну функцию `presence`."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal, pm_presence
from vera_shared.office.batch_stages import batch_now
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.intake_common import office_room
from vera_shared.room.work_start import BATCH, CLAIMS, confirms_start
from vera_shared.timeutil import utc_naive_now

#: Дольше этого без обращения и сигнала на связи не бывает никто: столько длится самый редкий опрос Комнаты.
HORIZON = timedelta(seconds=pm_presence.MAX_POLL_S + pm_presence.PULSE_TTL_S)


def lease_ends(now: datetime) -> tuple[Any, Any]:
    """Колонки: конец самой долгой живой аренды экземпляра и отдельно только карточек, работа над которыми начата.

    Выданная пачкой и ещё не начатая карточка занятостью не считается (batch_stages.reserved). Отбор идёт от карточек
    с живой арендой: их десятки, пачка и начало ищутся для каждой один раз, а не для каждого подключения."""
    held = select(
        Task.task_id, Task.lease_until, Task.lease_holder, Task.holder_instance, Task.holder_epoch,
        Task.holder_session, batch_now(Task).label("batch")).where(
            Task.room == office_room(), Task.lease_until > now, Task.lease_holder.is_not(None)).cte("held").c
    claim = aliased(Event)  # переподключение меняет аренду, но не пачку
    begun = exists().where(
        Event.room == office_room(), Event.task_id == held.task_id, confirms_start(Event),
        claim.room == Event.room, claim.task_id == Event.task_id, claim.fencing_token == Event.fencing_token,
        claim.kind.in_(CLAIMS), claim.data[BATCH].as_string() == held.batch)
    card = select(held.lease_until, held.lease_holder, held.holder_instance, held.holder_epoch, held.holder_session,
                  case((or_(held.batch.is_(None), begun), held.lease_until)).label("work_until")).cte("card").c
    mine = and_(card.lease_holder == Instance.principal, or_(
        and_(card.holder_instance == Instance.instance_id, card.holder_epoch == Instance.epoch),
        and_(card.holder_instance.is_(None), card.holder_session == Instance.client_info["session"].as_string())))
    return tuple(select(func.max(end)).where(mine).correlate(Instance).scalar_subquery()
                 for end in (card.lease_until, card.work_until))


def presence_now(principal: str, epoch: int, info: dict | None, seen: datetime,
                 reg: Reg | None, held: datetime | None, work: datetime | None, now: datetime) -> pm_presence.Presence:
    """`reg` — запись реестра любой эпохи: отключение владельцем действует и после переподключения."""
    current = reg is not None and reg.epoch == epoch and reg.principal == principal
    status = reg.status if reg is not None and (current or reg.status == "disabled") else ""
    return pm_presence.presence(
        info or {}, epoch, status, max(seen, reg.last_seen_at) if current else seen, now,
        room=office_room(), lease_until=held, work_until=work, server=principal.startswith(BROKER_PREFIX))


async def presence_version(s: AsyncSession) -> str:
    """Отпечаток состояний: сдвигается и от сигнала, и от его пропажи, но не от каждого повтора."""
    now = utc_naive_now()
    cut = now - HORIZON
    rows = await s.execute(
        select(Instance.instance_id, Instance.principal, Instance.epoch, Instance.client_info,
               Instance.last_seen_at, Reg, *lease_ends(now))
        .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
        .where(or_(Instance.last_seen_at >= cut, Reg.last_seen_at >= cut,
                   live_signal.beat_column() >= cut.isoformat()))
        .order_by(Instance.instance_id).execution_options(populate_existing=True))
    states = [(ident, found.state) for ident, principal, epoch, info, seen, reg, held, work in rows
              if (found := presence_now(principal, epoch, info, seen, reg, held, work, now)).alive]
    return hashlib.sha1(repr(states).encode()).hexdigest()[:16]
