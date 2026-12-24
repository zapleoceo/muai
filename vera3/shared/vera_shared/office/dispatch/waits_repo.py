"""SQL ожидания исполнителя брокера: паузы до названного сброса лимита и карточки, которые
автоподбор оставил. Паузы лежат в журнале исполнителей (office_executor_events), без миграции."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_office_registry import OfficeExecutorEventRow, OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.retry_repo import EXHAUSTED, _resets
from vera_shared.office.executors.broker_decline import QUOTA_MAX
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.registry.registry_repo import add_event

QUOTA_PAUSE = "quota_pause"
Pauses = tuple[tuple[datetime, datetime], ...]


def record_quota_pause(s: AsyncSession, executor_id: str, at: datetime, until: datetime) -> None:
    """at и until — UTC без зоны, как всё время в базе."""
    add_event(s, executor_id, QUOTA_PAUSE, at, {"until": until.isoformat()})


async def quota_pauses(s: AsyncSession, since: datetime, barred: Iterable[str]) -> Pauses:
    """Паузы исполнителей брокера, задевшие время после since, по порядку. barred — кому эта
    карточка не вернётся: ждать их сброса незачем."""
    ev, ex = OfficeExecutorEventRow, OfficeExecutorRow
    rows = await s.execute(select(ev.at, ev.data).join(ex, ex.executor_id == ev.executor_id).where(
        ex.principal.startswith(BROKER_PREFIX), ex.executor_id.not_in(list(barred)),
        ev.kind == QUOTA_PAUSE, ev.at > since - QUOTA_MAX).order_by(ev.at, ev.id))
    pauses = ((at, datetime.fromisoformat(data["until"])) for at, data in rows)
    return tuple((at, until) for at, until in pauses if until > since)


async def given_up(s: AsyncSession, room: str, since: datetime,
                   before: datetime) -> dict[date, list[str]]:
    """Карточки, которые автоподбор оставил с since до before, по дням; только те, что и сейчас
    свободны и ждут человека."""
    ev, task, later = RoomTaskEventRow, RoomTaskRow, aliased(RoomTaskEventRow)
    rows = await s.execute(select(ev.at, ev.task_id).join(
        task, (task.room == ev.room) & (task.task_id == ev.task_id)).where(
        ev.room == room, ev.kind == "watchdog_action", ev.at >= since, ev.at < before,
        ev.data["action"].as_string() == EXHAUSTED,
        task.status == "open", or_(task.lease_until.is_(None), task.lease_until <= before),
        ~exists().where(later.room == ev.room, later.task_id == ev.task_id, later.id > ev.id,
                        _resets(later)).correlate(ev)).order_by(ev.id))
    days: dict[date, list[str]] = {}
    for at, task_id in rows:
        days.setdefault(at.date(), []).append(task_id)
    return days
