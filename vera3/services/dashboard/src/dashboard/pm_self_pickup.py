"""Silent recovery: projects whose executors take cards themselves, and in any project a wait whose event came."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_recovery import recover, worth_locking
from vera_shared.office.self_pickup import in_self_pickup, is_self_pickup
from vera_shared.room.answer_requeue import requeue_answered
from vera_shared.room.attention import ANSWERED
from vera_shared.room.ci_wait import CiVerdict
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_status import FINAL_STATUSES, LIVE_STATUSES

from dashboard.ci_waits import next_verdict
from dashboard.pm_release_wait import refresh_release_waits

log = logging.getLogger(__name__)


async def _free(room: str, key: str, now: datetime, ci: CiVerdict | None = None) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
        if not row or row.status in FINAL_STATUSES:
            return False
        if not is_self_pickup(row.project) and not (row.waiting_until and row.waiting_until > now):
            return False  # the PM leads the other returns there
        label = (await attention_map(db, [row], now))[room, key]
        if label.state == ANSWERED and is_self_pickup(row.project):
            return await requeue_answered(db, row)
        return bool(await recover(db, row, label, now, ci=ci))


async def _ready(rows: list[Task], now: datetime) -> list[str]:
    """Cards worth a lock, in the same order. One unreadable card must not stop the others: then all are tried."""
    try:
        async with get_session() as db:
            labels = await attention_map(db, rows, now)
            found = await worth_locking(db, rows, labels, now)
        return [row.task_id for row in rows if row.task_id in found
                or labels[row.room, row.task_id].state == ANSWERED and is_self_pickup(row.project)]
    except Exception as exc:
        log.warning("Waiting cards are read one by one: %s", type(exc).__name__)
        return [row.task_id for row in rows]


async def free_ready_cards(now: datetime) -> list[str]:
    """A finished dependency, a finished CI check or an expired wait returns the card to the queue."""
    room = office_room()
    try:
        await refresh_release_waits(room, now)
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("PR release status deferred: %s", type(exc).__name__)
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(
            Task.room == room, Task.status.in_(LIVE_STATUSES),
            or_(Task.lease_until.is_(None), Task.lease_until <= now,
                Task.waiting_reason.like("claimed=%"),
                Task.waiting_reason.ilike("сброс лимита%"),
                Task.waiting_reason.like("Сброс лимита%"),
                Task.waiting_reason.ilike("ждёт сброса лимита%"),
                Task.waiting_reason.like("Ждёт сброса лимита%"),
                Task.waiting_reason.ilike("жду сброса лимита%"),
                Task.waiting_reason.like("Жду сброса лимита%"),
                Task.waiting_reason.ilike("ждёт лимита подписки%"),
                Task.waiting_reason.like("Ждёт лимита подписки%"),
                Task.waiting_reason.in_(("executor_quota", "the limit of the session"))),
            or_(in_self_pickup(Task.project) & or_(Task.status == "blocked", Task.waiting_until <= now),
                Task.waiting_until > now),
        ).order_by(Task.task_id)))
    freed = []
    for key in await _ready(rows, now):
        try:
            if await _free(room, key, now):
                freed.append(key)
        except Exception as exc:
            log.warning("Self-pickup recovery deferred: %s", type(exc).__name__)
    try:
        verdict, waiting = await next_verdict(room, now)
        for key in waiting if verdict else ():
            if await _free(room, key, now, verdict):
                freed.append(key)
    except Exception as exc:
        log.warning("CI wait deferred: %s", type(exc).__name__)
    return freed
