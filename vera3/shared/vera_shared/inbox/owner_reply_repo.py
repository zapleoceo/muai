"""Bounded candidates for an owner reply, independent of ingestion order."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import ColumnElement, String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND

_LIMIT = 200


def _same(key: str, value: object) -> ColumnElement[bool]:
    field = EventRow.metadata_[key].as_string()
    return field.is_(None) if value is None else cast(field, String) == str(value)


def _after(incoming: EventRow, chat: str) -> list[ColumnElement[bool]]:
    meta = incoming.metadata_ or {}
    return [EventRow.source == incoming.source, EventRow.account == incoming.account,
            EventRow.occurred_at >= incoming.occurred_at, EventRow.id != incoming.id,
            *(_same(key, meta.get(key)) for key in
              dict.fromkeys((chat, "telegram_slot", "thread_id", "message_thread_id")))]


async def candidates(db: AsyncSession, incoming: EventRow) -> list[EventRow]:
    """Messages that name this one as their parent: a Telegram reply or a mail In-Reply-To."""
    meta = incoming.metadata_ or {}
    own, parent, chat = (("message_id", "in_reply_to", "thread_id") if incoming.source == "gmail"
                         else ("msg_id", "reply_to_msg_id", "chat_id"))
    if meta.get(own) is None or meta.get(chat) is None:
        return []
    rows = await db.scalars(select(EventRow).where(
        _same(parent, meta[own]), EventRow.triage_status == "done", *_after(incoming, chat),
    ).order_by(EventRow.occurred_at.desc(), EventRow.id.desc()).limit(_LIMIT))
    return list(rows)


async def same_mail(db: AsyncSession, item: EventRow, accounts: set[str], *, sent: bool) -> list[EventRow]:
    """A bounded exact Internet message identity lookup, not a shared cross-mailbox provider thread."""
    meta = item.metadata_ or {}
    if item.source != "gmail" or not accounts or not meta.get("message_id") or not meta.get("in_reply_to"):
        return []
    rows = await db.scalars(select(EventRow).where(
        EventRow.source == "gmail", EventRow.account.in_(accounts), EventRow.id != item.id,
        EventRow.triage_status == "done", _same("message_id", meta["message_id"]),
        _same("in_reply_to", meta["in_reply_to"]), _same("direction", "sent" if sent else "received"),
        _same("author_role", "self" if sent else "counterparty"),
        EventRow.occurred_at >= item.occurred_at - timedelta(days=1),
        EventRow.occurred_at <= item.occurred_at + timedelta(days=1),
    ).order_by(EventRow.id).limit(20))
    return list(rows)


async def following(db: AsyncSession, incoming: EventRow) -> list[EventRow]:
    """What was said next in the same Telegram dialog, both sides, oldest first."""
    if (incoming.metadata_ or {}).get("chat_id") is None:
        return []
    rows = await db.scalars(select(EventRow).where(*_after(incoming, "chat_id"))
                            .order_by(EventRow.occurred_at, EventRow.id).limit(_LIMIT))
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
