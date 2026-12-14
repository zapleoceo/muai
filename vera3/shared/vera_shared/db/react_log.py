"""Text-free journal of reaction decisions, the replay guard, and the event cursor."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_react import TelegramReactCursor, TelegramReactLog
from vera_shared.timeutil import utc_naive_now


async def already_handled(event_id: int) -> bool:
    async with get_session() as db:
        return await db.scalar(select(TelegramReactLog.id).where(
            TelegramReactLog.event_id == event_id)) is not None


async def record(event_id: int, rule_id: int | None, action: str, outcome: str) -> bool:
    """One row per event; False if another pass already recorded it."""
    try:
        async with get_session() as db:
            db.add(TelegramReactLog(event_id=event_id, rule_id=rule_id, action=action,
                                    outcome=outcome, created_at=utc_naive_now()))
    except IntegrityError:
        return False
    return True


async def count_since(action: str, since: datetime,
                      outcomes: tuple[str, ...] | None = None) -> int:
    """outcomes narrows it to what was actually done (not claims or refusals)."""
    where = [TelegramReactLog.action == action, TelegramReactLog.created_at >= since]
    if outcomes is not None:
        where.append(TelegramReactLog.outcome.in_(outcomes))
    async with get_session() as db:
        return await db.scalar(select(func.count(TelegramReactLog.id)).where(*where)) or 0


async def cursor() -> int | None:
    async with get_session() as db:
        row = await db.get(TelegramReactCursor, 1)
        return row.last_event_id if row else None


async def start_at_newest() -> int:
    """First start: skip history, react only to what arrives from now on."""
    async with get_session() as db:
        newest = await db.scalar(select(func.max(EventRow.id))) or 0
    await advance(newest)
    return newest


async def advance(event_id: int) -> None:
    async with get_session() as db:
        row = await db.get(TelegramReactCursor, 1, with_for_update=True)
        if row is None:
            db.add(TelegramReactCursor(id=1, last_event_id=event_id, updated_at=utc_naive_now()))
        elif event_id > row.last_event_id:
            row.last_event_id = event_id
            row.updated_at = utc_naive_now()
