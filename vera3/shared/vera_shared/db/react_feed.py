"""What the reaction loop reads and queues: new Telegram events and digest rows."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_react import TelegramReactLog
from vera_shared.owner_mail.box import Letter, post_all
from vera_shared.telegram_react.match import marked_chat_id
from vera_shared.timeutil import utc_naive_now

CLAIMED = "claimed"
UNKNOWN = "unknown"
QUEUED = "queued"
DIGESTED = "digested"
DROPPED = "dropped"
CONTEXT_PENDING = "context_pending"
NOTIFIED = "notified"
RATE_LIMITED = "rate_limited"
GROUPED = "grouped"  # the owner was already told the same
_NOTICE_HANDLED = (CLAIMED, UNKNOWN, NOTIFIED, RATE_LIMITED)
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


def message_key(event: EventRow) -> str | None:
    """Same for every stored spelling of one Telegram message; None when it cannot be told."""
    meta = event.metadata_ or {}
    chat_id, msg_id = marked_chat_id(meta), meta.get("msg_id")
    if chat_id is None or not isinstance(msg_id, int) or isinstance(msg_id, bool):
        return None
    return f"{chat_id}:{msg_id}"


async def claim(event: EventRow, rule_id: int, action: str, outcome: str,
                letters: Iterable[Letter] = ()) -> bool:
    """The journal row that lets exactly one caller act on a message; False if it is taken.

    Unique on the event and on the message key, so neither a replay of the event nor the
    message's second spelling gets through. The letters to the owner are saved with the row.
    """
    try:
        async with get_session() as db:
            db.add(TelegramReactLog(event_id=event.id, rule_id=rule_id, action=action,
                                    outcome=outcome, created_at=utc_naive_now(),
                                    message_key=message_key(event)))
            await db.flush()
            await post_all(db, letters, utc_naive_now())
    except IntegrityError:
        return False
    return True


async def settle(event_id: int, outcome: str, letters: Iterable[Letter] = ()) -> None:
    """The claimed row gets its real outcome once the action is over."""
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).where(
            TelegramReactLog.event_id == event_id, TelegramReactLog.outcome == CLAIMED).values(
            outcome=outcome))
        await post_all(db, letters, utc_naive_now())


async def urgent_due(before: datetime, limit: int) -> list[tuple[EventRow, int]]:
    """Pending notifications whose private reply has had time to arrive."""
    async with get_session() as db:
        rows = await db.execute(select(EventRow, TelegramReactLog.rule_id).join(
            TelegramReactLog, TelegramReactLog.event_id == EventRow.id,
        ).where(TelegramReactLog.action == "notify", TelegramReactLog.outcome == CONTEXT_PENDING,
                TelegramReactLog.rule_id.is_not(None), EventRow.occurred_at <= before)
                                .order_by(EventRow.occurred_at, EventRow.id).limit(limit))
        return [(event, rule_id) for event, rule_id in rows if rule_id is not None]


async def take_context(event_ids: tuple[int, ...], rule_id: int, outcome: str = CLAIMED,
                       letters: Iterable[Letter] = ()) -> int | None:
    """Take one notification for the whole reply and settle the other queued fragments."""
    async with get_session() as db:
        rows = list(await db.scalars(select(TelegramReactLog).where(
            TelegramReactLog.event_id.in_(event_ids), TelegramReactLog.rule_id == rule_id,
            TelegramReactLog.action == "notify",
        ).order_by(TelegramReactLog.event_id).with_for_update()))
        candidates = [row for row in rows if row.outcome == CONTEXT_PENDING]
        if not candidates:
            return None
        if any(row.outcome in _NOTICE_HANDLED for row in rows):
            for row in candidates:
                row.outcome = GROUPED
            return None
        first, *duplicates = candidates
        first.outcome = outcome
        for row in duplicates:
            row.outcome = GROUPED
        await post_all(db, letters, utc_naive_now())
        return first.event_id


async def take_digest(event_ids: list[int],
                      compose: Callable[[list[EventRow]], Letter | None]) -> list[int]:
    """queued → digested together with the summary of the rows this caller won."""
    async with get_session() as db:
        taken = (await db.scalars(update(TelegramReactLog).where(
            TelegramReactLog.event_id.in_(event_ids), TelegramReactLog.outcome == QUEUED).values(
            outcome=DIGESTED).returning(TelegramReactLog.event_id))).all()
        events = await db.scalars(select(EventRow).where(EventRow.id.in_(taken)).order_by(EventRow.id))
        if taken and (letter := compose(list(events.all()))):
            await post_all(db, [letter], utc_naive_now())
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
