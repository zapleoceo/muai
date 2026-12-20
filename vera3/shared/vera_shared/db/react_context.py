"""The last few stored messages of one Telegram chat, for drafting a reply."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Text, cast, func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.telegram_react.match import marked_chat_id, stored_chat_ids

# A bounded window keeps the query on the occurred_at index instead of the whole table.
WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class ChatLine:
    own: bool
    author: str
    text: str
    event_id: int | None = None
    at: datetime | None = None


def _body(content: str) -> str:
    head, sep, body = content.partition("\n---\n")
    return body if sep else content


async def chat_lines(chat_id: int, up_to_event_id: int, limit: int = 10,
                     *, after: timedelta | None = None) -> list[ChatLine]:
    """Oldest first, with an optional short look-ahead for a private message burst."""
    contextual = after is not None
    async with get_session() as db:
        anchor = await db.get(EventRow, up_to_event_id)
        if anchor is None or anchor.account not in (None, "userbot"):
            return []
        # Text, like the (metadata->>'chat_id') indexes (046): supergroup ids overflow INTEGER.
        # Both spellings of the chat id are looked up, then only rows of this very chat kept:
        # a raw channel id can equal a user's id.
        query = select(EventRow).where(
            EventRow.source == "telegram",
            func.coalesce(EventRow.account, "userbot") == "userbot",
            EventRow.occurred_at >= anchor.occurred_at - WINDOW,
            cast(EventRow.metadata_["chat_id"].as_string(), Text).in_(stored_chat_ids(chat_id)),
        )
        if contextual:
            query = query.where(EventRow.triage_status != HIDDEN_STATUS)
        found = (await db.scalars(query.where(EventRow.id <= up_to_event_id)
            .order_by(EventRow.occurred_at.desc(), EventRow.id.desc()).limit(limit * 3))).all()
        following = []
        if after:
            following = (await db.scalars(query.where(
                EventRow.id > up_to_event_id, EventRow.occurred_at >= anchor.occurred_at,
                EventRow.occurred_at <= anchor.occurred_at + after,
            ).order_by(EventRow.occurred_at, EventRow.id).limit(limit * 3))).all()
    future = [r for r in following if marked_chat_id(r.metadata_ or {}) == chat_id][:limit - 1]
    past = [r for r in found if marked_chat_id(r.metadata_ or {}) == chat_id][:limit - len(future)]
    return [ChatLine((r.metadata_ or {}).get("direction") == "sent",
                     str((r.metadata_ or {}).get("author_label") or ""),
                     _body(r.content_text or ""),
                     r.id if contextual else None, r.occurred_at if contextual else None)
            for r in (*reversed(past), *future)]


async def source_message_id(event_id: int) -> int | None:
    async with get_session() as db:
        row = await db.get(EventRow, event_id)
    msg_id = (row.metadata_ or {}).get("msg_id") if row and row.account in (None, "userbot") else None
    return msg_id if isinstance(msg_id, int) else None
