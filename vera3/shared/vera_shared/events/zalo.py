"""Ограниченное чтение сохранённых событий личного Zalo."""
from __future__ import annotations

from typing import Any

from sqlalchemy import String, and_, cast, func, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.events.visibility import HIDDEN_STATUS

_SHOWN = (Event.source == "zalo", Event.triage_status != HIDDEN_STATUS)


def _meta(key: str) -> Any:
    return cast(Event.metadata_[key].as_string(), String)


async def chats(*, account: str | None, query: str | None, limit: int, offset: int) -> list[dict[str, Any]]:
    inner = select(
        Event.account, Event.category, Event.occurred_at,
        _meta("chat_id").label("chat_id"), _meta("chat_title").label("title"),
    ).where(*_SHOWN, Event.category.in_(("private", "group")))
    if account:
        inner = inner.where(Event.account == account)
    row = inner.subquery().c
    title, last = func.max(row.title), func.max(row.occurred_at)
    stmt = select(
        row.account, row.category.label("kind"), row.chat_id, title.label("title"),
        last.label("last_at"), func.count().label("messages"),
    ).group_by(row.account, row.category, row.chat_id)
    if query:
        stmt = stmt.having(or_(
            title.icontains(query, autoescape=True), row.chat_id.icontains(query, autoescape=True),
        ))
    async with get_session() as db:
        rows = await db.execute(stmt.order_by(
            last.desc(), row.account, row.category, row.chat_id,
        ).limit(limit).offset(offset))
        return [dict(row) for row in rows.mappings()]


async def history(*, account: str, kind: str, chat_id: str, limit: int, before_id: int | None) -> list[Event]:
    scope = (*_SHOWN, Event.account == account, Event.category == kind, _meta("chat_id") == chat_id)
    stmt = select(Event).where(*scope)
    async with get_session() as db:
        if before_id is not None:
            before = await db.scalar(select(Event).where(*scope, Event.id == before_id))
            if before is None:
                raise LookupError("cursor_not_found_in_chat")
            stmt = stmt.where(or_(
                Event.occurred_at < before.occurred_at,
                and_(Event.occurred_at == before.occurred_at, Event.id < before.id),
            ))
        return list(await db.scalars(stmt.order_by(Event.occurred_at.desc(), Event.id.desc()).limit(limit)))
