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
#: события заявки исполнителя (enrollment.office_hello): поле claimed_projects
CLAIM_KINDS = ("hello", "reconnect")
Pauses = tuple[tuple[datetime, datetime], ...]


def record_quota_pause(s: AsyncSession, executor_id: str, at: datetime, until: datetime) -> None:
    """at и until — UTC без зоны, как всё время в базе."""
    add_event(s, executor_id, QUOTA_PAUSE, at, {"until": until.isoformat()})


async def quota_pauses(s: AsyncSession, since: datetime, barred: Iterable[str]) -> Pauses:
    """Паузы исполнителей брокера, задевшие время после since, по порядку. barred — кому эта
    карточка не вернётся: ждать их сброса незачем. Пауза кончается не позже первой следующей
    заявки того же исполнителя с проектами: на паузе заявка пуста, а непустая значит, что
    лимит вернулся раньше названного срока (или исполнитель перезапущен без паузы)."""
    ev, ex = OfficeExecutorEventRow, OfficeExecutorRow
    rows = (await s.execute(select(ev.executor_id, ev.at, ev.data).join(
        ex, ex.executor_id == ev.executor_id).where(
        ex.principal.startswith(BROKER_PREFIX), ex.executor_id.not_in(list(barred)),
        ev.kind == QUOTA_PAUSE, ev.at > since - QUOTA_MAX).order_by(ev.at, ev.id))).all()
    if not rows:
        return ()
    resumed = await _claims_after(s, {who for who, _, _ in rows}, min(at for _, at, _ in rows))
    pauses = sorted(
        (at, _lifted(datetime.fromisoformat(data["until"]), at, resumed.get(who, ())))
        for who, at, data in rows)
    return tuple((at, until) for at, until in pauses if until > since and until > at)


async def _claims_after(s: AsyncSession, executors: set[str],
                        after: datetime) -> dict[str, list[datetime]]:
    """Время непустых заявок (hello, reconnect) этих исполнителей после after, по порядку."""
    ev = OfficeExecutorEventRow
    rows = await s.execute(select(ev.executor_id, ev.at, ev.data).where(
        ev.executor_id.in_(sorted(executors)), ev.kind.in_(CLAIM_KINDS),
        ev.at > after).order_by(ev.at, ev.id))
    claims: dict[str, list[datetime]] = {}
    for who, at, data in rows:
        if (data or {}).get("claimed_projects"):
            claims.setdefault(who, []).append(at)
    return claims


def _lifted(until: datetime, at: datetime, claims: Iterable[datetime]) -> datetime:
    """Конец паузы: названный сброс или первая непустая заявка после её начала."""
    return min(until, next((c for c in claims if c > at), until))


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
