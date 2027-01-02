"""A request ends when the state that allowed it is gone. An unread one waits for its session's next visit."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.delivery import pickup_backoff, selection
from vera_shared.office import common_pool, fitness
from vera_shared.room.personal import is_personal

HOLD_CHECK = timedelta(seconds=15)
DEVICE = "в карточке названо устройство, нужна сессия на нём"


async def shared(db: AsyncSession, task: Task) -> Row | None:
    """The reason to offer this card to the common pool, or None if it stays with its own executors."""
    if task.owner or await common_pool.card_closed(db, task):
        return None
    return common_pool.evidence(task.project, task.task_id)


async def obstacle(db: AsyncSession, task: Task, now: datetime) -> str:
    """What the live sessions lack to get this card now. Empty: one of them could take it."""
    lacking: Counter = Counter()
    routes = await selection.pm_routes(
        db, now, task.project, task.title or "", private=is_personal(task), skip_task=task.task_id,
        common_pool=bool(await shared(db, task)), needs=await fitness.card_needs(db, task), lacking=lacking)
    if routes:
        return ""
    device = [DEVICE] if await common_pool.card_closed(db, task) else []
    return "; ".join([*device, *selection.shortage(lacking)])


async def _withdrawn(db: AsyncSession, task: Task, ticket: Row) -> bool:
    """A corrected project or a device added to the text ends a request that only the old state allowed."""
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
