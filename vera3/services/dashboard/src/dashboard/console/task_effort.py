"""Read-only work and usage evidence for one Office card, without message bodies."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.intervals import WORK, build_segments
from vera_shared.room.owner_block import (
    BY_OWNER,
    PAUSE_KINDS,
    SNOOZE_ACTION,
    parse_snooze,
)
from vera_shared.room.work_start import start_marks

from dashboard.console import card_accounting_repo as repo
from dashboard.console.card_tokens import SESSION


def timeline(events, lease_until: datetime | None, now: datetime) -> tuple[list, list]:
    """Executor segments and the owner's holds that stop the clock for all of them."""
    # Owner actions affect every lane. In particular, a resume by the owner
    # cannot start another executor lane or override an executor's own pause.
    lanes, holds = [], []
    paused = snooze = None
    for event in events:
        if event.kind in PAUSE_KINDS and event.by == BY_OWNER:
            if event.kind == "paused":
                paused = paused or event.at
            elif paused is not None:
                holds.append((paused, event.at))
                paused = None
        elif event.kind == "watchdog_action" and event.action == SNOOZE_ACTION:
            if snooze:
                holds.append((snooze[0], min(snooze[1], event.at)))
            until = parse_snooze({"until": event.until})
            snooze = (event.at, until) if until and until > event.at else None
        elif event.kind == "waiting":
            lanes.append(SimpleNamespace(kind=event.kind, agent=event.agent, session=event.session,
                                         at=event.at, data={"until_seconds": event.wait_s}))
        else:
            lanes.append(event)
    if paused:
        holds.append((paused, now))
    if snooze:
        holds.append(snooze)
    holds.sort()
    return build_segments(lanes, now=now, lease_until=lease_until), holds


def active_time(span, holds, since: datetime | None = None) -> timedelta:
    cursor = max(span.start, since) if since else span.start
    active = max(span.end - cursor, timedelta())
    for start, end in holds:
        if start >= span.end:
            break
        left, right = max(start, cursor), min(end, span.end)
        if right > left:
            active -= right - left
            cursor = right
    return active


def _work(events, lease_until: datetime | None, now: datetime) -> tuple[list[str], int | None]:
    performers = {}
    elapsed = timedelta()
    segments, holds = timeline(events, lease_until, now)
    for span in segments:
        if span.kind != WORK:
            continue
        active = active_time(span, holds)
        if active:
            performers[span.session or span.agent] = None
            elapsed += active
    return list(performers), int(elapsed.total_seconds()) if performers else None


async def load_events(db: AsyncSession, room: str, task_id: str, now: datetime):
    return await db.execute(
        select(
            Event.agent, Event.session, Event.kind, Event.at,
            Event.data["by"].as_string().label("by"),
            Event.data["action"].as_string().label("action"),
            Event.data["until"].as_string().label("until"),
            Event.data["until_seconds"].label("wait_s"),
            Event.data["estimate_hours"].label("estimate_hours"),
            Event.data["previous_estimate_hours"].label("previous_hours"),
            Event.data["estimate_reason"].as_string().label("estimate_reason"), *start_marks(Event),
        ).where(Event.room == room, Event.task_id == task_id, Event.at <= now).order_by(Event.id)
    )


async def _tokens(db: AsyncSession, room: str, task_id: str, now: datetime) -> tuple[int | None, bool]:
    """The sum and whether a part of it may be in the tokens of another card too."""
    inputs = await repo.read_inputs(db, room, [task_id])
    receipts = (await repo.read_receipts(db, room, [task_id], inputs, now)).get(task_id, [])
    if not receipts or not all(r.counted for r in receipts):
        return None, False
    shared: set[str] = set()
    if any(r.operation == SESSION for r in receipts):
        shared = await repo.read_shared_receipts(db, room, await repo.read_marks(db, room, [task_id], now), now)
    return sum(r.tokens_in + r.tokens_out for r in receipts), any(r.key in shared for r in receipts)


async def task_effort(db: AsyncSession, room: str, task_id: str, now: datetime) -> dict:
    """Return actual performers, measured work seconds and exact attributed tokens."""
    task = (await db.execute(
        select(Task.lease_until).where(Task.room == room, Task.task_id == task_id)
    )).one_or_none()
    if task is None:
        return {"performers": [], "work_seconds": None, "tokens": None, "tokens_uncertain": False}
    events = await load_events(db, room, task_id, now)
    performers, seconds = _work(events, task.lease_until, now)
    tokens, uncertain = await _tokens(db, room, task_id, now)
    return {"performers": performers, "work_seconds": seconds, "tokens": tokens, "tokens_uncertain": uncertain}
