"""Владение карточками за период для Ганта: границы аренды из журнала, без текстов."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event

from dashboard.console.office_telemetry_timing import BOUNDARIES, lease_spans

_MAX_LEASE_EVENTS = 25_000


async def _leases(
    db: AsyncSession, room: str, start: datetime, now: datetime, tasks: dict[str, Any]
) -> dict[str, Any]:
    core = (
        Event.task_id,
        Event.at,
        Event.kind,
        Event.agent,
        Event.fencing_token.label("fence"),
        Event.data["lease_until"].as_string().label("expires"),
        Event.id,
    )
    previous = (
        select(
            *core,
            func.row_number()
            .over(
                partition_by=Event.task_id,
                order_by=(Event.at.desc(), Event.id.desc()),
            )
            .label("rn"),
        )
        .where(Event.room == room, Event.at < start, Event.kind.in_(BOUNDARIES))
        .subquery()
    )
    carry = (
        await db.execute(
            select(previous).where(
                previous.c.rn == 1,
                previous.c.kind.in_(("claimed", "rebind", "handoff_accept")),
            )
        )
    ).all()
    current = (
        await db.execute(
            select(*core)
            .where(
                Event.room == room,
                Event.at.between(start, now),
                Event.kind.in_(BOUNDARIES),
            )
            .order_by(Event.at.desc(), Event.id.desc())
            .limit(_MAX_LEASE_EVENTS + 1)
        )
    ).all()
    if len(current) > _MAX_LEASE_EVENTS:
        # Omitting a middle boundary could join two different leases.
        return {"spans": [], "gaps": 0, "truncated": True}
    events = sorted(
        (e for e in [*carry, *current] if e.task_id in tasks),
        key=lambda e: (e.at, e.id),
    )
    spans, gaps = lease_spans(events, tasks, start=start, now=now)
    return {"spans": spans, "gaps": gaps, "truncated": False}
