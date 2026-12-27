"""Conditions still pending after a watchdog timer freed a manually queued card."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.owner_block import OWNER_LABELS
from vera_shared.room.source_kind import SERVICE


async def expired_external_wait(db: AsyncSession, task: Task, answered: bool) -> tuple[int, str, datetime] | None:
    """A timer freed a deliberately parked card without resolving its recorded condition."""
    if task.auto_pickup or answered or task.waiting_reason is not None or not task.responsible:
        return None
    events = select(Event).where(Event.room == task.room, Event.task_id == task.task_id)
    returned = await db.scalar(events.where(
        Event.fencing_token == task.fencing_token, Event.source_kind == SERVICE,
        or_(and_(Event.kind == "watchdog_action", Event.agent == "watchdog",
                 Event.data["action"].as_string() == "pm_requeue"),
            and_(Event.kind == "lease_expired", Event.data["freed"].as_boolean().is_(True))),
    ).order_by(Event.id.desc()).limit(1))
    if not returned:
        return None
    data = returned.data or {}
    if returned.kind == "watchdog_action" and (
            data.get("auto_pickup") is not False or data.get("ci") or data.get("from") == "blocked"):
        return None
    wait = await db.scalar(events.where(Event.kind == "waiting", Event.id < returned.id)
                           .order_by(Event.id.desc()).limit(1))
    if not wait or wait.fencing_token is None or wait.fencing_token > task.fencing_token:
        return None
    seconds = (wait.data or {}).get("until_seconds")
    if type(seconds) is not int or not 60 <= seconds <= 604800:
        return None
    due = wait.at + timedelta(seconds=seconds)
    if returned.kind == "watchdog_action" and due > returned.at:
        return None
    # Only the lease modes that preserve a wait can account for a changed fence.
    if wait.fencing_token != task.fencing_token:
        carried = list(await db.scalars(events.with_only_columns(Event.fencing_token).where(
            Event.id > wait.id, Event.id < returned.id, Event.kind == "rebind",
            Event.data["mode"].as_string().in_(("rebind", "takeover")),
        ).order_by(Event.id)))
        if (len(carried) != task.fencing_token - wait.fencing_token
                or any(fence != wait.fencing_token + i for i, fence in enumerate(carried, 1))):
            return None
    # A fresh claim, new work, an explicit resolution or reassignment supersedes the wait.
    reassigned = and_(Event.kind == "metadata_updated", or_(
        Event.data["after"]["responsible"].as_string().is_distinct_from(
            Event.data["before"]["responsible"].as_string()),
        Event.data["auto_pickup"].as_boolean().is_(True),
        Event.data["after"]["auto_pickup"].as_boolean().is_(True)))
    if await db.scalar(events.with_only_columns(Event.id).where(Event.id > wait.id, or_(
            Event.kind.in_(("claimed", "handoff_accept", "offer_accepted", "progress", "unblocked",
                            "resumed", "recovered", "wait_resolved", "start_approved")),
            and_(Event.kind == "rebind", Event.data["mode"].as_string() == "renewed"),
            reassigned)).limit(1)):
        return None
    data = wait.data or {}
    owner = data.get("decision_owner")
    if owner and owner in (task.depends_on or ()):
        return None  # _free already confirmed the named dependencies are done
    if not owner and not data.get("ci"):
        # Older callers explicitly opted out of pickup before setting an unstructured wait.
        opt_out = await db.scalar(events.where(
            Event.id < wait.id, Event.fencing_token == wait.fencing_token, Event.agent == wait.agent,
            Event.kind == "metadata_updated", Event.data["auto_pickup"].as_boolean().is_not(None),
        ).order_by(Event.id.desc()).limit(1))
        if not opt_out or opt_out.data.get("auto_pickup") is not False:
            return None
    if not isinstance(owner, str) or not owner or owner in OWNER_LABELS:
        owner = task.responsible
    return wait.id, owner, due
