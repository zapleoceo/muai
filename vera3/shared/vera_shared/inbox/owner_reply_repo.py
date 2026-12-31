"""Bounded candidates for an owner reply, independent of ingestion order."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow


async def candidates(db: AsyncSession, incoming: EventRow) -> list[EventRow]:
    rows = await db.scalars(select(EventRow).where(
        EventRow.source == "telegram", EventRow.account == incoming.account,
        EventRow.nature == "my_intent", EventRow.triage_status == "done",
        EventRow.occurred_at >= incoming.occurred_at,
    ).order_by(EventRow.occurred_at.desc(), EventRow.id.desc()).limit(200))
    return list(rows)
