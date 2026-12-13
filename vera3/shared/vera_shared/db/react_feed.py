"""What the reaction loop reads and queues: new Telegram events and digest rows."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select, update

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_react import TelegramReactLog
from vera_shared.timeutil import utc_naive_now

CLAIMED = "claimed"
UNKNOWN = "unknown"
QUEUED = "queued"
DIGESTED = "digested"
DROPPED = "dropped"
# Ids are handed out before commit: a row younger than this may still have an older,
# uncommitted neighbour, and moving the cursor past it would lose that neighbour.
SETTLE = timedelta(seconds=3)


async def new_events(after_id: int, limit: int) -> list[EventRow]:
    """Settled Telegram events past the cursor, oldest first."""
    async with get_session() as db:
        return list((await db.scalars(select(EventRow).where(
            EventRow.id > after_id, EventRow.source == "telegram",
            EventRow.received_at <= utc_naive_now() - SETTLE).order_by(
            EventRow.id).limit(limit))).all())


async def events_by_ids(event_ids: list[int]) -> list[EventRow]:
    if not event_ids:
        return []
    async with get_session() as db:
        return list((await db.scalars(select(EventRow).where(
            EventRow.id.in_(event_ids)).order_by(EventRow.id))).all())


async def queued_digests() -> dict[int, list[tuple[int, datetime]]]:
    """Rule id → (event id, queued at) of messages waiting for that rule's digest."""
    async with get_session() as db:
        rows = (await db.execute(select(
            TelegramReactLog.rule_id, TelegramReactLog.event_id, TelegramReactLog.created_at
        ).where(TelegramReactLog.action == "digest", TelegramReactLog.outcome == QUEUED).order_by(
            TelegramReactLog.id))).all()
    waiting: dict[int, list[tuple[int, datetime]]] = {}
    for rule_id, event_id, queued_at in rows:
        waiting.setdefault(rule_id or 0, []).append((event_id, queued_at))
    return waiting


async def settle(event_id: int, outcome: str) -> None:
    """The claimed row gets its real outcome once the action is over."""
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).where(
            TelegramReactLog.event_id == event_id, TelegramReactLog.outcome == CLAIMED).values(
            outcome=outcome))


async def take_digest(event_ids: list[int]) -> list[int]:
    """queued → digested before the summary is sent; only the rows this caller won."""
    async with get_session() as db:
        taken = (await db.scalars(update(TelegramReactLog).where(
            TelegramReactLog.event_id.in_(event_ids), TelegramReactLog.outcome == QUEUED).values(
            outcome=DIGESTED).returning(TelegramReactLog.event_id))).all()
    return sorted(taken)


async def close_digest(event_ids: list[int], frm: str, outcome: str) -> None:
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).where(
            TelegramReactLog.event_id.in_(event_ids), TelegramReactLog.outcome == frm).values(
            outcome=outcome))


async def outcomes_since(outcome: str, since: datetime) -> int:
    async with get_session() as db:
        return await db.scalar(select(func.count(TelegramReactLog.id)).where(
            TelegramReactLog.outcome == outcome, TelegramReactLog.created_at >= since)) or 0
