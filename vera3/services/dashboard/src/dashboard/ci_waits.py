"""Ask GitHub about the checks that cards wait for. One check per turn: the hourly limit is shared."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.ci_wait import CiCheck, CiVerdict, verdict
from vera_shared.room.task_attention import attention_map
from vera_shared.room.wait_link import awaited_ci

from dashboard.pm_recovery import ready_for_event

CHECK_EVERY = timedelta(minutes=3)
_KEEP = timedelta(days=7)
_asked: dict[CiCheck, datetime] = {}


async def _awaited(room: str, now: datetime) -> dict[CiCheck, list[str]]:
    """Cards that only their check holds back: a paused one must not spend requests."""
    found: dict[CiCheck, list[str]] = {}
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(
            Task.room == room, Task.status.in_(("open", "in_progress")), Task.waiting_until > now,
            or_(Task.lease_until.is_(None), Task.lease_until <= now)).order_by(Task.task_id)))
        labels = await attention_map(db, rows, now)
        for row in rows:
            check = await awaited_ci(db, row)
            if check and await ready_for_event(db, row, labels[room, row.task_id], now):
                found.setdefault(check, []).append(row.task_id)
    return found


async def next_verdict(room: str, now: datetime) -> tuple[CiVerdict | None, list[str]]:
    """The result of the check asked about longest ago, with the cards that wait for it."""
    if _asked and now - max(_asked.values()) < CHECK_EVERY:
        return None, []
    if not (awaited := await _awaited(room, now)):
        return None, []
    for old in [check for check, at in _asked.items() if now - at > _KEEP]:
        del _asked[old]
    check = min(awaited, key=lambda c: (_asked.get(c, datetime.min), c))
    _asked[check] = now
    return await verdict(check), awaited[check]
