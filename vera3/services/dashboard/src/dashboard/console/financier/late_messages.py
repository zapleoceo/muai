"""Look up only events with settled reviews that can match a later posting."""
from __future__ import annotations

from datetime import datetime
from itertools import batched
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_money import EventMoneyRow as Money

from dashboard.console.financier.event_queue import KIND


def _event_ids(keys: list[str]) -> list[int]:
    # Studio keys can be arbitrary strings. Only the decimal representation of a bigint matches.
    ids = []
    for key in keys:
        if len(key) <= 20 and key.removeprefix("-").isdecimal():
            value = int(key)
            if str(value) == key and -(2**63) <= value < 2**63:
                ids.append(value)
    return ids


async def candidates(db: AsyncSession, settled: tuple[str, ...], since: datetime) -> dict[int, dict[str, Any]]:
    pending = (Doc.kind == KIND, Doc.body["decision"].as_string().in_(settled),
               Doc.body["operation"].as_string().is_(None))
    keys = await db.scalars(select(Doc.id).where(*pending))
    messages: dict[int, dict[str, Any]] = {}
    for ids in batched(_event_ids(list(keys)), 500):
        # Drive the lookup by events_pkey, rechecking the review in case it changed between reads.
        has_money = select(Money.id).where(Money.event_id == Event.id).exists()
        rows = await db.execute(
            select(Event.id, Event.occurred_at.label("at"), Event.content_text.label("content"))
            .join(Doc, Doc.id == cast(Event.id, String))
            .where(Event.id.in_(ids), *pending, Event.triage_status.is_distinct_from("hidden"),
                   or_(Event.occurred_at >= since, has_money)))
        page = {m["id"]: {**m, "money": []} for m in rows.mappings()}
        if not page:
            continue
        amounts = await db.execute(
            select(Money.event_id, Money.amount, Money.currency, Money.occurred_at)
            .where(Money.event_id.in_(list(page))).order_by(Money.id))
        for amount in amounts.mappings():
            page[amount["event_id"]]["money"].append(dict(amount))
        messages.update(page)
    return messages
