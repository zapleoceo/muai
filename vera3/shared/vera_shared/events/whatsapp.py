"""Чтение личного WhatsApp из событий Веры: чаты, история, одно сообщение по точному ID."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from sqlalchemy import String, and_, case, cast, func, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.events.visibility import HIDDEN_STATUS

SOURCE = "whatsapp"


def _meta(key: str) -> Any:
    return cast(Event.metadata_[key].as_string(), String)


_SHOWN = (Event.source == SOURCE, Event.triage_status != HIDDEN_STATUS)


def event_id(account: str, chat_id: str, message_id: str) -> str:
    """Тот же ключ, что строит приёмник (`eventId` в events.mjs)."""
    raw = json.dumps([account, chat_id, message_id], separators=(",", ":"), ensure_ascii=False)
    return "wa:" + hashlib.sha256(raw.encode()).hexdigest()


def body_of(event: Event) -> str:
    """Слова сообщения без шапки «Author/Chat/Direction», которую добавил приёмник."""
    text = event.content_text or ""
    head, mark, words = text.partition("\n---\n")
    return words if mark and head.startswith("Author: ") else text


async def message(account: str, chat_id: str, message_id: str) -> Event | None:
    async with get_session() as db:
        return await db.scalar(select(Event).where(
            *_SHOWN, Event.source_event_id == event_id(account, chat_id, message_id)))


async def chat_known(account: str, chat_id: str) -> bool:
    async with get_session() as db:
        return await db.scalar(select(Event.id).where(
            *_SHOWN, Event.account == account, _meta("chat_id") == chat_id).limit(1)) is not None


async def chats(*, account: str | None, query: str | None, limit: int, offset: int) -> list[dict[str, Any]]:
    """Чаты от свежих к старым. Имя берётся из сообщений, где оно известно."""
    # Ключи JSON уходят параметрами, поэтому Postgres группирует только по готовым столбцам.
    inner = select(Event.account, Event.occurred_at, _meta("chat_id").label("chat_id"),
                   _meta("chat_title").label("chat_title"), _meta("chat_type").label("type")).where(*_SHOWN)
    if account:
        inner = inner.where(Event.account == account)
    row = inner.subquery().c
    title = func.max(case((row.chat_title != row.chat_id, row.chat_title)))
    last = func.max(row.occurred_at)
    stmt = select(row.account, row.chat_id, title.label("title"), func.count().label("messages"),
                  func.max(row.type).label("type"), last.label("last_at")).group_by(row.account, row.chat_id)
    if query:
        stmt = stmt.having(or_(title.icontains(query, autoescape=True), row.chat_id.icontains(query, autoescape=True)))
    async with get_session() as db:
        rows = await db.execute(stmt.order_by(last.desc(), row.chat_id).limit(limit).offset(offset))
        return [dict(found) for found in rows.mappings()]


async def history(account: str, chat_id: str, *, limit: int, before: Event | None = None) -> Sequence[Event]:
    """Сообщения чата от новых к старым, до указанного."""
    stmt = select(Event).where(*_SHOWN, Event.account == account, _meta("chat_id") == chat_id)
    if before is not None:
        stmt = stmt.where(or_(Event.occurred_at < before.occurred_at,
                              and_(Event.occurred_at == before.occurred_at, Event.id < before.id)))
    async with get_session() as db:
        return (await db.scalars(stmt.order_by(Event.occurred_at.desc(), Event.id.desc()).limit(limit))).all()
