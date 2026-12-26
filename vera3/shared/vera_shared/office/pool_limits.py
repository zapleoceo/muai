"""Which accounts get no more offers of the common pool. The console counts them (`inbox.pool_limits`)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item

KIND = "pool_principal"
DELIVERY = "inbox_delivery"
OFFERS = 2
MISSES = 3
PAUSE = timedelta(minutes=30)


async def closed(db: AsyncSession, room: str, now: datetime, skip_task: str | None = None) -> set[str]:
    """Accounts with enough unanswered pool offers, or paused after consecutive misses."""
    body = Item.body
    tickets = await db.scalars(select(body).where(
        Item.kind == DELIVERY, body["room"].as_string() == room, body["state"].as_string() == "sent",
        body["deadline"].as_string() > now.isoformat(timespec="microseconds")))
    waiting = Counter(ticket.get("recipient") for ticket in tickets
                      if ticket.get("pool") and ticket["task"] != skip_task)
    full = {name for name, count in waiting.items() if name and count >= OFFERS}
    for row in await db.scalars(select(Item).where(Item.kind == KIND)):
        if row.body["count"] >= MISSES and now < datetime.fromisoformat(row.body["at"]) + PAUSE:
            full.add(row.id)
    return full
