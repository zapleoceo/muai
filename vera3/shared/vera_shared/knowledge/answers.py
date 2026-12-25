"""Ответ на вопрос: короткое «да» значимо, только если известно, на что оно отвечает.

Связь берётся из самого источника (ответ на сообщение), а не угадывается по соседству в чате.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.events_view import WITHDRAWN_STATUSES, EventHead, EventView


def parent_event_id(view: EventView) -> str | None:
    """Id события, на которое отвечают: тот же чат, другой номер сообщения."""
    message, reply = view.metadata.get("msg_id"), view.metadata.get("reply_to_msg_id")
    if not message or not reply or view.metadata.get("external_reply"):
        return None
    tail = f":{message}"
    return view.event_id.removesuffix(tail) + f":{reply}" if view.event_id.endswith(tail) else None


async def answering_rows(s: AsyncSession, views: Iterable[EventHead]) -> frozenset[int]:
    """Номера событий, которые отвечают на сообщение с вопросом того же источника и аккаунта."""
    views = [v for v in views if isinstance(v, EventView)]
    parents = {(v.source, v.account, parent) for v in views
               if (parent := parent_event_id(v))}
    if not parents:
        return frozenset()
    e = EventRow
    rows = await s.execute(select(e.source, e.account, e.source_event_id, e.content_text).where(
        e.triage_status.not_in(sorted(WITHDRAWN_STATUSES)),
        or_(*(and_(e.source == source, e.account.is_not_distinct_from(account), e.source_event_id == event)
              for source, account, event in parents))))
    asked = {(r[0], r[1], r[2]) for r in rows if "?" in message_body(r[3] or "")}
    return frozenset(v.row_id for v in views
                     if (v.source, v.account, parent_event_id(v)) in asked)
