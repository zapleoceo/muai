"""Recognize replies to factual PM requests under the existing task lock."""
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

ACTION = "block_review_reply"
RELEASE_REPLY = "release_review_reply"
REQUEST_PREFIX = "pm-check-"


def request_id(room: str, task_id: str, event_id: int) -> str:
    return REQUEST_PREFIX + sha256(f"{room}:{task_id}:{event_id}".encode()).hexdigest()[:32]


def release_checkable(task: RoomTaskRow, now: datetime) -> bool:
    """An expired assignment may need evidence, but never transfer its lease here."""
    if task.lease_holder:
        return (task.status in ("open", "in_progress") and task.lease_until is not None
                and task.lease_until <= now)
    return task.status == "open"


async def record_reply(db: AsyncSession, task: RoomTaskRow, reply: RoomMessageRow,
                       identity: LeaseIdentity) -> None:
    """Record one reply under the task lock in the message transaction."""
    if task.recovery_hold or task.waiting_decision_owner or task.pending_handoff_to:
        return
    if release_checkable(task, utc_naive_now()):
        await _release_reply(db, task, reply, identity)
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


async def _release_reply(db: AsyncSession, task: RoomTaskRow, reply: RoomMessageRow,
                         identity: LeaseIdentity) -> None:
    """A signed reply ends only this request. Neither QA nor the task state changes."""
    from vera_shared.room import qa

    if (task.waiting_reason or task.waiting_until or task.owner
            or not (reply.body or "").strip()):
        return
    check = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id,
        Event.kind == "watchdog_action", Event.agent == "watchdog", Event.source_kind == SERVICE,
        Event.data["action"].as_string().in_(("pm_followup", RELEASE_REPLY))
    ).order_by(Event.id.desc()).limit(1))
    data = check.data or {} if check else {}
    if (not check or data.get("release_review") is not True
            or check.fencing_token != task.fencing_token
            or data.get("reviewer_principal") != reply.from_agent
            or data.get("reviewer_instance") != identity.instance_id
            or data.get("reviewer_epoch") != identity.epoch
            or (reply.from_session is not None and reply.from_session != data.get("reviewer"))
            or reply.in_reply_to != request_id(task.room, task.task_id, check.id)):
        return
    verdict = await qa.latest(db, task)
    if not verdict or verdict.kind != "qa_passed" or verdict.id != data.get("qa_revision"):
        return
    due = utc_naive_now() + timedelta(minutes=15)
    await record_event(db, room=task.room, task_id=task.task_id, kind="watchdog_action",
                       agent="watchdog", source_kind=SERVICE, fencing_token=task.fencing_token,
                       data={"action": RELEASE_REPLY, "stage": "qa_passed",
                             "qa_revision": verdict.id,
                             "request_event_id": check.id, "reply_id": reply.id,
                             "due": due.isoformat()})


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
