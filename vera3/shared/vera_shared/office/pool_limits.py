"""Historical pool delivery counters never exclude an account."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

KIND = "pool_principal"


async def closed(db: AsyncSession, room: str, now: datetime, skip_task: str | None = None) -> set[str]:
    """Missed or unanswered offers leave the account in the common queue."""
    return set()
