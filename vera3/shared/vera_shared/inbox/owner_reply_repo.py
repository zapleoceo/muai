"""Bounded candidates for an owner reply, independent of ingestion order."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND


async def candidates(db: AsyncSession, incoming: EventRow) -> list[EventRow]:
    rows = await db.scalars(select(EventRow).where(
        EventRow.source == "telegram", EventRow.account == incoming.account,
        EventRow.nature == "my_intent", EventRow.triage_status == "done",
        EventRow.occurred_at >= incoming.occurred_at,
    ).order_by(EventRow.occurred_at.desc(), EventRow.id.desc()).limit(200))
    return list(rows)


async def delivered_questions(db: AsyncSession, room: str, limit: int = 20) -> list[Item]:
    body = Item.body
    rows = await db.scalars(select(Item).where(
        Item.kind == KIND, body["room"].as_string() == room,
        body["status"].as_string() == "open",
        body["owner_decision"].as_boolean().is_(True),
        body["delivery"].as_string() == "sent",
    ).order_by(body["reply_checked_at"].as_string().asc().nulls_first(), Item.id)
        .limit(limit).with_for_update(skip_locked=True))
    return list(rows)
