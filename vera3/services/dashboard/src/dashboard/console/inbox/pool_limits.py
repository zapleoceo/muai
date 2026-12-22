"""Pool limits per account. Many sessions of one account must not hold or miss every card."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task

from dashboard.console.inbox import jobs
from dashboard.console.inbox.policy import Row

KIND = "pool_principal"
OFFERS = 2
MISSES = 3
PAUSE = timedelta(minutes=30)


async def closed(db: AsyncSession, room: str, now: datetime, skip_task: str | None = None) -> set[str]:
    """Accounts with enough unanswered pool offers, or paused after consecutive misses."""
    body = Item.body
    tickets = await db.scalars(select(body).where(
        Item.kind == jobs.DELIVERY, body["room"].as_string() == room, body["state"].as_string() == "sent",
        body["deadline"].as_string() > jobs.stamp(now)))
    waiting = Counter(ticket.get("recipient") for ticket in tickets
                      if ticket.get("pool") and ticket["task"] != skip_task)
    full = {name for name, count in waiting.items() if name and count >= OFFERS}
    for row in await db.scalars(select(Item).where(Item.kind == KIND)):
        if row.body["count"] >= MISSES and now < datetime.fromisoformat(row.body["at"]) + PAUSE:
            full.add(row.id)
    return full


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
