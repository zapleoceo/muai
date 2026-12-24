"""Time a card waits only for the quota of the server executors, kept in its journal without a migration.

It is not the lack of an executor: the limit of the wait does not run (`RetryPlan.waited`), and the offer goes out
by itself once the subscription has room again. One event opens such a period and one closes it. An offer or a claim
closes it too."""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_quota
from vera_shared.office.batches import batch_mode
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.retry_repo import NO_QUOTA
from vera_shared.office.dispatch.waits_repo import Pauses
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.routing import policy_repo
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

#: the period goes on, whoever compares it with the present cuts it
OPEN = datetime.max
STARTED = ("Ждёт запаса подписки: у серверных исполнителей он меньше 10% или не подтверждён. "
           "Предложение уйдёт само, когда запас вернётся.")
OVER = "Запас подписки больше не причина ожидания."


async def withheld(s: AsyncSession, row: RoomTaskRow, barred: Collection[str], now: datetime) -> bool:
    """Server executors that may take this card are ready, and the quota stops every one of them.
    Without quota an executor announces no free project, so its projects are not asked about."""
    if batch_mode() != "on":
        return False
    ex, grant = OfficeExecutorRow, await policy_repo.current_grant(s, row.room, row.project or "")
    ready = tuple(await s.scalars(select(ex.executor_id).where(
        ex.principal.startswith(BROKER_PREFIX), ex.principal.in_(policy_repo.principals_of(grant)),
        ex.status == "ready", ex.ready_until > now, or_(ex.paused_until.is_(None), ex.paused_until <= now))))
    ready = await offers_repo.offerable(s, row, ready, barred, now)
    for ident in ready:
        if (await batch_quota.cards_left(s, ident, (row.room, row.task_id), new_run=True)).cards:
            return False
    return bool(ready)


async def periods(s: AsyncSession, room: str, task_id: str) -> Pauses:
    ev = RoomTaskEventRow
    found: list[tuple[datetime, datetime]] = []
    since: datetime | None = None
    for at, data in await s.execute(select(ev.at, ev.data).where(
            ev.room == room, ev.task_id == task_id, or_(ev.kind.in_(("offer_sent", "claimed")), and_(
                ev.kind == "watchdog_action", ev.data["action"].as_string() == NO_QUOTA))).order_by(ev.id)):
        starts = (data or {}).get("action") == NO_QUOTA and data["waits"]
        if starts:
            since = since or at
        elif since:
            found.append((since, at))
            since = None
    return (*found, (since, OPEN)) if since else tuple(found)


async def is_open(s: AsyncSession, room: str, task_id: str) -> bool:
    past = await periods(s, room, task_id)
    return bool(past) and past[-1][1] == OPEN


async def note(s: AsyncSession, row: RoomTaskRow, waits: bool) -> None:
    """Only a change is written, not every pass."""
    if waits != await is_open(s, row.room, row.task_id):
        await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action", source_kind=SERVICE,
                           fencing_token=row.fencing_token, text=STARTED if waits else OVER,
                           data={"action": NO_QUOTA, "waits": waits})
