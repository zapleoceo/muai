"""Estimate of the agent's own work on one card: history, what is left, waiting apart."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.redact_view import redact_view
from vera_shared.room.intervals import BLOCKED, PAUSED, REVIEW, UNKNOWN, WAITING, WORK
from vera_shared.room.task_status import FINAL_STATUSES

from dashboard.console.card_coverage import MARK_GAP
from dashboard.console.contracts import EstimatePoint, EstimateView, QueueItem, WaitTime
from dashboard.console.task_effort import (
    active_time,
    load_event_groups,
    load_events,
    timeline,
)

CLOSED = FINAL_STATUSES
WAIT_KINDS = (WAITING, BLOCKED, REVIEW, PAUSED)


def _union(spans: list) -> timedelta:
    total, edge = timedelta(), datetime.min
    for span in sorted(spans, key=lambda s: s.start):
        start = max(span.start, edge)
        if span.end > start:
            total += span.end - start
            edge = span.end
    return total


def _stands(row: Any, now: datetime) -> bool:
    """The row alone says that no time of readiness can be named, whatever the journal holds."""
    if row.status == "blocked" or row.lease_until is None or row.lease_until <= now:
        return True
    # контроль внешнего условия не назначает время начала работы
    return bool(row.waiting_decision_owner) or (row.waiting_until is not None and row.waiting_until > now)


def _ready_at(row: Any, segments: list, holds: list, left: timedelta,
              now: datetime) -> datetime | None:
    if _stands(row, now) or any(a <= now <= b for a, b in holds):
        return None
    return now + left if any(s.holding and s.end == now for s in segments) else None


def _spent(segments: list, holds: list, since: datetime | None) -> tuple[timedelta | None, timedelta]:
    """Recorded work after the estimate, None without a finished run, and the time nobody knows about."""
    if since is None:
        return None, timedelta()
    work = [active_time(s, holds, since) for s in segments if s.kind == WORK and s.end > since]
    other = [active_time(s, holds, since) for s in segments if s.kind != WORK and (s.holding or s.kind == UNKNOWN)]
    return sum(work, timedelta()) if work else None, sum(other, timedelta())


def _estimates(events: list) -> list:
    # A handoff offer is only a proposal: it counts after the recipient accepts it.
    return [e for e in events if e.estimate_hours is not None and e.kind != "handoff_offer"]


def _outlook(row: Any, estimates: list, segments: list, holds: list,
             now: datetime) -> tuple[timedelta | None, timedelta, datetime | None]:
    """What is left of an open card, the time nobody knows about and when the card is ready."""
    since = estimates[-1].at if estimates else None
    spent, unmarked = _spent(segments, holds, since)
    left = ready = None
    # The rule of `card_coverage`: what is not marked is unknown, so without a finished run nothing is compared.
    covered = since is not None and unmarked <= MARK_GAP
    if spent is not None or covered:
        left = max(timedelta(hours=row.estimate_hours) - (spent or timedelta()), timedelta())
    if left and covered:
        ready = _ready_at(row, segments, holds, left, now)
    return left, unmarked, ready


async def task_estimate(db: AsyncSession, row: Any, now: datetime, events: list | None = None) -> EstimateView:
    events = list(await load_events(db, row.room, row.task_id, now)) if events is None else events
    segments, holds = timeline(events, row.lease_until, now)
    estimates = _estimates(events)
    history = [
        EstimatePoint(at=e.at, agent=e.agent, hours=e.estimate_hours, previous=e.previous_hours,
                      reason=redact_view(e.estimate_reason) if e.estimate_reason else None)
        for e in estimates if e.estimate_hours != e.previous_hours
    ]
    first = row.estimate_hours
    if history:
        first = history[0].hours if history[0].previous is None else history[0].previous
    closed = row.status in CLOSED
    left = ready = unmarked = None
    if not closed and row.estimate_hours is not None:
        left, unmarked, ready = _outlook(row, estimates, segments, holds, now)
    waits = [WaitTime(kind=kind, seconds=int(total.total_seconds()))
             for kind in WAIT_KINDS
             if (total := _union([s for s in segments if s.kind == kind]))]
    return EstimateView(
        closed=closed, first_hours=first, ready_at=ready, waits=waits, history=history,
        remaining_seconds=None if left is None else int(left.total_seconds()),
        unmarked_seconds=int(unmarked.total_seconds()) if unmarked and unmarked > MARK_GAP else 0)


async def with_forecasts(items: list[QueueItem], rows: list[RoomTaskRow], now: datetime) -> list[QueueItem]:
    eligible = {(row.room, row.task_id): (item, row) for item, row in zip(items, rows, strict=True)
                if item.board_stage == "work" and item.holder and row.estimate_hours is not None
                and row.status not in CLOSED and not _stands(row, now)}
    if eligible:
        async with get_session() as db:
            events = await load_event_groups(db, set(eligible), now)
            for key, (item, row) in eligible.items():
                journal = events.get(key, [])
                if estimates := _estimates(journal):  # без записанной оценки срока нет, отрезки не нужны
                    item.forecast_at = _outlook(row, estimates, *timeline(journal, row.lease_until, now), now)[2]
    return items
