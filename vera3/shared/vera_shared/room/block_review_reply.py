"""Recognize replies to factual PM requests under the existing task lock."""
from __future__ import annotations

from hashlib import sha256

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

ACTION = "block_review_reply"
REQUEST_PREFIX = "pm-check-"


def request_id(room: str, task_id: str, event_id: int) -> str:
    return REQUEST_PREFIX + sha256(f"{room}:{task_id}:{event_id}".encode()).hexdigest()[:32]


async def record_reply(db: AsyncSession, task: RoomTaskRow, reply: RoomMessageRow,
                       identity: LeaseIdentity) -> None:
    """Record one reply under the task lock in the message transaction."""
    if task.waiting_decision_owner or task.pending_handoff_to:
        return
    if task.status != "blocked" or not task.waiting_until or reply.status != "blocked":
        return
    prior = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id,
        or_(Event.kind.in_(("blocked", "waiting", "released", "rebind", "unblocked", "resumed")),
            and_(Event.kind == "watchdog_action", Event.data["action"].as_string().in_(
                ("blocked_dispatch", "pm_followup", ACTION)))),
    ).order_by(Event.id.desc()).limit(1))
    data = prior.data if prior and isinstance(prior.data, dict) else {}
    if (not prior or prior.source_kind != SERVICE or data.get("action") != "pm_followup"
            or not data.get("block_review")
            or data.get("checked_wait") != task.waiting_until.isoformat()
            or prior.fencing_token != task.fencing_token
            or data.get("reviewer_instance") != identity.instance_id
            or data.get("reviewer_principal") != reply.from_agent
            or (reply.from_session is not None and data.get("reviewer") != reply.from_session)
            or reply.in_reply_to != request_id(task.room, task.task_id, prior.id)):
        return
    await record_event(db, room=task.room, task_id=task.task_id, kind="watchdog_action",
                       agent="watchdog", source_kind=SERVICE, fencing_token=task.fencing_token,
                       data={"action": ACTION, "request_event_id": prior.id, "reply_id": reply.id})


async def acknowledged(db: AsyncSession, task: RoomTaskRow, prior: dict) -> bool:
    if (not task.waiting_until or not prior.get("block_review")
            or prior.get("checked_wait") != task.waiting_until.isoformat()):
        return False
    return bool(await db.scalar(select(Event.id).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "watchdog_action",
        Event.source_kind == SERVICE, Event.fencing_token == task.fencing_token,
        Event.data["action"].as_string() == ACTION,
        Event.data["request_event_id"].as_string() == str(prior["id"]),
    ).limit(1)))
