"""Messages of one dialog that came before an event. Read only, hidden events never appear."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import String, and_, cast, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.telegram_peer import marked_chat_id, stored_chat_ids

DIALOG_KEYS = ("chat_id", "thread_id", "meeting_id", "session_id", "subject")
HISTORY_DAYS = 90


def same_dialog(event: Event):
    """SQL condition for the dialog of this event, or None if the source does not name one."""
    meta = event.metadata_ or {}
    if event.source == "telegram":
        peer = marked_chat_id(meta)
        match = None if peer is None else cast(Event.metadata_["chat_id"].as_string(), String).in_(stored_chat_ids(peer))
    else:
        key = next((k for k in DIALOG_KEYS if meta.get(k)), None)
        match = None if key is None else cast(Event.metadata_[key].as_string(), String) == str(meta[key])
    return None if match is None else and_(Event.source == event.source, Event.account == event.account, match)


async def dialog_before(event: Event, *, limit: int) -> list[dict]:
    """Up to `limit` earlier messages of the same dialog, oldest first, no older than HISTORY_DAYS.

    The text comes whole: the reader masks secrets first and cuts after (`mask_then_cut`),
    a cut in SQL would split a key before the mask could see it."""
    match = same_dialog(event)
    if match is None or limit <= 0:
        return []
    earlier = or_(Event.occurred_at < event.occurred_at,
                  and_(Event.occurred_at == event.occurred_at, Event.id < event.id))
    stmt = (select(Event.id, Event.occurred_at, Event.metadata_.label("meta"),
                   Event.content_text.label("text"))
            .where(match, earlier, Event.triage_status != HIDDEN_STATUS,
                   Event.occurred_at >= event.occurred_at - timedelta(days=HISTORY_DAYS))
            .order_by(Event.occurred_at.desc(), Event.id.desc()).limit(limit))
    async with get_session() as s:
        rows = (await s.execute(stmt)).mappings().all()
    return [dict(row) for row in reversed(rows)]
