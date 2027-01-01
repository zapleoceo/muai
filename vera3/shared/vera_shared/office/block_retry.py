"""Repeated obstacles slow pickup and become a PM step on the original card."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.backoff import exp_backoff
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

#: that many same blocks in a row are a step for PM. For a server executor the timer also starts no more paid runs
SAME_RUNS = 3
#: the numbers of one run in its note: without them the same outcome reads the same
_RUN = re.compile(r"\brun-\d+|\brun \d+, seq \d+|\b[0-9a-f]{40}\b")


def _of_broker(event: Event) -> bool:
    return (event.agent or "").startswith(BROKER_PREFIX)


def _reason(event: Event) -> str:
    """The obstacle itself. A server executor adds the numbers and the report of its run to every note."""
    text = " ".join((event.text or "").split())
    return _RUN.sub("", text.split(" — checkpoint:")[0]) if _of_broker(event) else text


async def ready(db: AsyncSession, row: Task, now: datetime) -> bool:
    from vera_shared.office import pm_acceptance, pm_engine
    from vera_shared.office.pm_recovery import stopped

    blocks = list(await db.scalars(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id,
        or_(stopped(Event), Event.kind.in_(("done", "cancelled"))),
    ).order_by(Event.id.desc())))
    if not blocks or blocks[0].kind in ("done", "cancelled"):
        return True
    latest = blocks[0]
    if (pm_engine.takes_new() and latest.at + timedelta(minutes=15) > now
            and await pm_acceptance.current(db, row, latest)):
        return False
    reason = _reason(latest)
    # recover() has already verified that all dependencies are done. Their
    # completion resolves this specific block, unlike another failed attempt.
    if any(reason == f"depends_on={key}" for key in row.depends_on or ()):
        return True
    fences: set[int] = set()
    for event in blocks:
        if event.kind in ("done", "cancelled") or _reason(event) != reason:
            break
        fences.add(event.fencing_token)
    count = len(fences)
    if count >= SAME_RUNS:
        text = f"PM: устранить повторную помеху — {reason}"
        if not any(step.get("text") == text for step in row.steps or ()):
            row.steps = [*(row.steps or ()), {"text": text, "done": False}]
            await record_event(
                db, room=row.room, task_id=row.task_id, kind="metadata_updated",
                agent="watchdog", source_kind=SERVICE, fencing_token=row.fencing_token,
                text=text, data={"steps": row.steps},
            )
    if count >= SAME_RUNS and _of_broker(latest) and pm_engine.takes_new():
        return False  # no timer: PM reads a block only while the card waits for nothing else
    until = latest.at + timedelta(seconds=exp_backoff(count, 60, cap=1800, max_exponent=5))
    if until > now:
        row.waiting_until = max(row.waiting_until or until, until)
        return False
    return True
