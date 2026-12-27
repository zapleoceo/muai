"""A request ends when the state that allowed it is gone. An unread one waits for its session's next visit."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.delivery import pickup_backoff
from vera_shared.office import common_pool
from vera_shared.room import personal
from vera_shared.room.personal import is_personal

HOLD_CHECK = timedelta(seconds=15)


async def shared(db: AsyncSession, task: Task) -> Row | None:
    """The reason to offer this card to the common pool, or None if it stays with its own executors."""
    if task.owner or await common_pool.card_closed(db, task):
        return None
    return common_pool.evidence(task.project, task.task_id, is_personal(task))


async def _withdrawn(db: AsyncSession, task: Task, ticket: Row) -> bool:
    """A corrected project or a device added to the text ends a request that only the old state allowed."""
    if is_personal(task):
        return not personal.private_recipient(ticket.get("recipient") or "", task.responsible)
    return bool(ticket.get("pool")) and not await shared(db, task)


async def _hold(db: AsyncSession, item: Item, task: Task, now: datetime, details: Row) -> bool:
    """Nobody else can take the card, so an unread request waits for the next visit of its session.

    The deadline stays in the past. Another session may take the card through room_task_next, and
    every pass looks for another executor again."""
    if (details["state"] != "sent" or details.get("target") != task.responsible
            or await _withdrawn(db, task, details)):
        return False
    until = (pickup_backoff.closes_at(details) if details.get(pickup_backoff.WAIT)
             else await pickup_backoff.unread_until(db, task.room, details, now))
    if not until or now >= until:
        return False
    if not task.next_checkpoint_at or task.next_checkpoint_at <= now:
        task.next_checkpoint_at = until
    # The search for another executor must not leave a pause for the request that is still open.
    item.body = details
    jobs.finish(item, "sent", due=min(until, now + HOLD_CHECK), wait_until=jobs.stamp(until))
    return True
