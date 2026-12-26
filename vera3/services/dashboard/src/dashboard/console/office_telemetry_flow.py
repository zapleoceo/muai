"""Поток периода: поступления входящих по каналам, создание и закрытие карточек; только время и вид."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.task_status import FINAL_STATUSES

from dashboard.console.office_telemetry_timing import event_buckets

INBOX_SOURCE = {
    "telegram": "telegram",
    "gmail": "email",
    "outlook": "email",
    "email": "email",
    "voice": "voice",
    "voice_help": "voice",
    "vera_listener": "voice",
    "listener": "voice",
    "slack": "slack",
    "office": "office",
    "chatgpt": "office",
}
_FINAL = FINAL_STATUSES
_MAX_FLOW = 70_000


async def _flow(
    db: AsyncSession,
    room: str,
    start: datetime,
    now: datetime,
    tasks: dict[str, Any],
    hours: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    incoming = (
        await db.execute(
            select(Inbox.received_at, Inbox.source, Inbox.source_kind, Inbox.source_ref)
            .where(Inbox.received_at.between(start, now))
            .order_by(Inbox.received_at.desc(), Inbox.id.desc())
            .limit(_MAX_FLOW + 1)
        )
    ).all()
    terminal = (
        await db.execute(
            select(Event.task_id, Event.kind, func.min(Event.at))
            .where(
                Event.room == room,
                Event.kind.in_(_FINAL),
                Event.at.between(start, now),
            )
            .group_by(Event.task_id, Event.kind)
            .order_by(func.min(Event.at).desc())
            .limit(_MAX_FLOW + 1)
        )
    ).all()
    # An intake receipt is not a second queued obligation. Every stable
    # source may contribute one arrival, even when it later becomes a task.
    by_origin = {(kind, ref): (at, source) for at, source, kind, ref in incoming[:_MAX_FLOW]}
    detected = [
        (at, INBOX_SOURCE.get((source or kind).lower(), "other"))
        for (kind, _ref), (at, source) in by_origin.items()
    ]
    task_events = [
        (t.created_at, "created")
        for t in tasks.values()
        if start <= t.created_at <= now
    ]
    task_events += [
        (at, kind) for task_id, kind, at in terminal[:_MAX_FLOW] if task_id in tasks
    ]
    return (
        event_buckets(detected, start, now, hours),
        event_buckets(task_events, start, now, hours),
        max(len(incoming), len(terminal)) > _MAX_FLOW,
    )
