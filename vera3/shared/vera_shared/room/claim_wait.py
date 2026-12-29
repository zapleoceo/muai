"""Verified claim milestones. A proposed assignee is not a lease."""
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.privacy import visible
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.wait_link import claim_target, wait_events


async def _target(db: AsyncSession, row: Task, key: str, *, lock=False) -> Task | None:
    if row.task_id == key or is_personal(row):
        return None
    query = select(Task).where(
        Task.room == row.room, Task.task_id == key, visible(Task.room, Task.task_id))
    if lock:
        query = query.with_for_update(skip_locked=True).execution_options(populate_existing=True)
    target = await db.scalar(query)
    return target if target and not is_personal(target) else None


async def validate_target(db: AsyncSession, row: Task, key: str) -> None:
    target = await _target(db, row, key)
    if not target or target.status in FINAL_STATUSES:
        raise ValueError("claimed requires another visible active Office card")


async def claimed(db: AsyncSession, row: Task, now: datetime) -> Event | None:
    key = claim_target(row.waiting_reason)
    if not key or row.waiting_decision_owner or row.pending_handoff_to:
        return None
    wait = (await wait_events(db, [row])).get(row.task_id)
    if (not wait or wait.fencing_token != row.fencing_token
            or (wait.data or {}).get("await_claim") != key):
        return None
    target = await _target(db, row, key, lock=True)
    if not target or target.status != "in_progress" or not target.lease_holder:
        return None
    if target.lease_until is None or target.lease_until <= now:
        return None
    evidence = Event.kind.in_(("claimed", "handoff_accept"))
    if target.holder_instance and target.holder_epoch is not None:
        evidence = or_(evidence, and_(
            Event.kind == "rebind",
            Event.data["mode"].as_string() == "rebind",
            Event.data["from_instance"].as_string() == target.holder_instance,
            Event.data["to_instance"].as_string() == target.holder_instance,
            Event.data["epoch"].as_integer() == target.holder_epoch,
        ))
    accepted = await db.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == key, evidence,
        Event.fencing_token == target.fencing_token, Event.agent == target.lease_holder,
    ).limit(1))
    return wait if accepted else None


async def wake_holder(db: AsyncSession, row: Task, now: datetime, wait_id: int) -> str:
    """Caller locked both cards and verified the lease, wait and dependency."""
    clear_holder_wait(row)
    row.next_checkpoint_at = min(row.lease_until, now + timedelta(minutes=10))
    row.updated_at = now
    text = "Связанную карточку взяли в работу. Проверь следующий шаг."
    await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       agent="watchdog", source_kind=SERVICE, text=text,
                       fencing_token=row.fencing_token,
                       data={"action": "claim_wait_met", "wait_id": wait_id})
    await add_message(db, room=row.room, task_id=row.task_id, to_agent=row.lease_holder,
                      from_agent="watchdog", message_id=f"pm-claim-wait-{wait_id}", body=text)
    return text
