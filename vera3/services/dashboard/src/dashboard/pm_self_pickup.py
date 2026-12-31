"""Silent recovery: projects whose executors take cards themselves, and in any project a wait whose event came."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.executors.broker_marks import has_live_mark
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_recovery import recover, worth_locking
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.answer_requeue import requeue_answered
from vera_shared.room.attention import ANSWERED, DEFAULT_STALE_WINDOW
from vera_shared.room.ci_wait import CiVerdict
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_status import FINAL_STATUSES, LIVE_STATUSES
from vera_shared.room.wait_expiry import _expire_wait

from dashboard import pm_sweep
from dashboard.ci_waits import next_verdict
from dashboard.pm_release_wait import refresh_release_waits

log = logging.getLogger(__name__)


async def _free(room: str, key: str, now: datetime, ci: CiVerdict | None = None) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
        if not row or row.status in FINAL_STATUSES:
            return False
        if await _expire_wait(db, row, now):
            return True
        if not is_self_pickup(row.project) and not (row.waiting_until and row.waiting_until > now):
            return False  # the PM leads the other returns there
        label = (await attention_map(db, [row], now))[room, key]
        if label.owner_paused:
            return False
        if label.state == ANSWERED and is_self_pickup(row.project):
            return await requeue_answered(db, row)
        return bool(await recover(db, row, label, now, ci=ci))


async def _ready(rows: list[Task], now: datetime) -> list[str]:
    """Keep the batch read, including waits formerly excluded from PM recovery."""
    if not rows:
        return []
    try:
        async with get_session() as db:
            labels = await attention_map(db, rows, now)
            found = await worth_locking(db, rows, labels, now)
            found.update(await db.scalars(select(Task.task_id).where(
                Task.room == rows[0].room, Task.task_id.in_([r.task_id for r in rows]),
                has_live_mark())))
        for row in rows:
            label = labels[row.room, row.task_id]
            if label.state == ANSWERED and is_self_pickup(row.project):
                found.add(row.task_id)
            if (owner_wait(row) or label.state in {"paused", "needs_owner"}
                    or label.question_with or label.owner_paused):
                deadline = row.waiting_until or (
                    (label.since or row.updated_at) + DEFAULT_STALE_WINDOW)
                if deadline <= now:
                    found.add(row.task_id)
        return [row.task_id for row in rows if row.task_id in found]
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
        ).order_by(Task.task_id)))
    freed = []
    for key in pm_sweep.rotate("wait_recovery", await _ready(rows, now)):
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
