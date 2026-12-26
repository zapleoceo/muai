"""Pool limits per account. Many sessions of one account must not hold or miss every card."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.pool_limits import KIND, MISSES, OFFERS, PAUSE, closed

from dashboard.console.inbox import jobs
from dashboard.console.inbox.policy import Row

__all__ = ["KIND", "MISSES", "OFFERS", "PAUSE", "answered", "closed", "missed"]


async def missed(db: AsyncSession, task: Task, ticket: Row, deadline: datetime) -> None:
    """Count one unanswered pool offer for its account, once per offer."""
    name = ticket.get("recipient")
    if not ticket.get("pool") or not name:
        return
    offer = f"{task.room}:{task.task_id}:{jobs.stamp(deadline)}"
    row = await db.get(Item, (KIND, name), with_for_update=True)
    if row is None:
        db.add(Item(kind=KIND, id=name, body={"count": 1, "at": jobs.stamp(deadline), "offer": offer}))
        await db.flush()
    elif row.body["offer"] != offer:
        row.body = {"count": row.body["count"] + 1, "at": max(row.body["at"], jobs.stamp(deadline)), "offer": offer}


async def answered(db: AsyncSession, ticket: Row) -> None:
    """An accepted pool offer ends the series of misses."""
    if (ticket.get("pool") and ticket.get("recipient")
            and (row := await db.get(Item, (KIND, ticket["recipient"]), with_for_update=True))):
        row.body = {**row.body, "count": 0}
