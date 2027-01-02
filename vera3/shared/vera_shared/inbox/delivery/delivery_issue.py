"""A pickup request goes to one account, and the ticket records when it went and when receipt is due."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.delivery import (
    assignment,
    coordinator,
    pickup_backoff,
    selection,
)
from vera_shared.office import common_pool
from vera_shared.office.dispatcher_names import DISPATCHER
from vera_shared.room.messages import add_message
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

ACK = timedelta(seconds=120)
CHECK = timedelta(seconds=3)
PRINCIPALS = dict(common_pool.DIRECTORY)


async def issue(db: AsyncSession, task: Task, attempt: int, *, reserve: bool = False, recipient: str | None = None,
                session: str | None = None) -> str:
    """Return the account that the request went to. The ticket must name the same one."""
    target = task.responsible
    if reserve:
        pick = await coordinator.choose(db, utc_naive_now(), DISPATCHER)
        if not pick.recipient:
            return recipient or ""  # every coordinator is gone, the card itself shows that nobody took it
        target, recipient = pick.name, recipient or pick.recipient
    if not target or not recipient and target not in PRINCIPALS:
        raise ValueError("unknown delivery route")
    recipient = recipient or await selection._account(db, task.room, target, utc_naive_now())
    payload = selection.pickup_request(
        task.room, task.task_id, target, recipient, attempt=attempt, reserve=reserve, session=session
    )
    await add_message(db, **payload)
    return recipient


async def _record_sent(db: AsyncSession, item: Item, task: Task, now: datetime, attempt: int,
                       *, recipient: str | None = None, pool: Row | None = None,
                       chosen: assignment.Assignee | None = None) -> None:
    deadline = now + ACK
    if not task.next_checkpoint_at or task.next_checkpoint_at > deadline:
        task.next_checkpoint_at = deadline
    await record_event(
        db, room=task.room, task_id=task.task_id, kind="metadata_updated",
        agent="office_dashboard", source_kind="service",
        data={"responsible": task.responsible, "next_checkpoint_at": task.next_checkpoint_at.isoformat(),
              **({"pool": pool} if pool else {}),
              **({"assigned": chosen.name} if chosen else {}),
              **(chosen.ticket if chosen and chosen.name == task.responsible else {})},
    )
    dropped = {"escalated_at", "reason", "steady", "pool", "verify_access", "instance", "epoch",
               pickup_backoff.EXHAUSTED, pickup_backoff.WAIT}
    item.body = ({key: value for key, value in item.body.items() if key not in dropped}
                 | ({"pool": pool} if pool else {})
                 | (chosen.ticket if chosen and chosen.name == task.responsible else {}))
    jobs.finish(
        item, "sent", target=task.responsible, due=now + CHECK,
        recipient=recipient or PRINCIPALS.get(task.responsible),
        sent_at=jobs.stamp(now), attempt=attempt,
        delivery_ms=jobs.elapsed(datetime.fromisoformat(item.body["at"]), now),
        deadline=jobs.stamp(deadline),
    )


async def issue_initial_pm(db: AsyncSession, task: Task, recipient: str, now: datetime,
                           *, pool: Row | None = None) -> None:
    """Reserve the slot in the same transaction as the first addressed PM request."""
    await issue(db, task, 0, recipient=recipient)
    item = await db.scalar(select(Item).where(
        Item.kind == jobs.DELIVERY, Item.body["room"].as_string() == task.room,
        Item.body["task"].as_string() == task.task_id, Item.body["state"].as_string() == "queued",
    ).order_by(Item.id).limit(1))
    if item:
        await _record_sent(db, item, task, now, 0, recipient=recipient, pool=pool)
