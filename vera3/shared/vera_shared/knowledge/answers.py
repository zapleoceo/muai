"""Ответ на вопрос: короткое «да» значимо, только если известно, на что оно отвечает.

Связь берётся из самого источника (ответ на сообщение), а не угадывается по соседству в чате.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.events_view import WITHDRAWN_STATUSES, EventHead, EventView, event_key
from vera_shared.knowledge.extraction import EventContext, Question
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.personal_events import explicitly_personal

_REPLY = ("reply_to_msg_id", "external_reply", "in_thread", "in_reply_to")


def parent_event_id(view: EventView) -> str | None:
    """Id события, на которое отвечают: тот же чат, другой номер сообщения. У ветки Slack это её корень."""
    if view.source == "slack":
        channel, root = view.metadata.get("channel_id"), view.metadata.get("thread_ts")
        return f"{channel}:{root}" if view.metadata.get("in_thread") and channel and root else None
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


async def parent_contexts(s: AsyncSession, row_ids: Iterable[int]) -> dict[int, EventContext]:
    """Исходный вопрос читается строго и проверяется ещё и рядом с записью: его текст уходит в факт из ответа,
    поэтому личная карточка или вердикт закрывают его и при отметке «рабочее»."""
    ids = list(row_ids)
    contexts = await load_contexts(s, ids)
    for row_id in await explicitly_personal(s, ids):
        contexts[row_id] = replace(contexts.get(row_id, EventContext()), personal=True)
    return contexts


async def load_questions(s: AsyncSession, views: Iterable[EventView],
                         is_open: Callable[[str, str], bool]) -> dict[int, Question | None]:
    """На что отвечает событие: исходное сообщение или None, если его не видно. Не ответов в словаре нет.
    Сообщение без вопроса тоже здесь: закрывает ли оно ответ, решает `kept_out`, а вопрос в нём ищут правила.

    Письмо-ответ точного исходного сообщения не называет, поэтому у него тоже None."""
    replies = {v.row_id: event_key(v.source, v.account, parent) if (parent := parent_event_id(v)) else None
               for v in views if any(v.metadata.get(mark) for mark in _REPLY)}
    rows = (await s.execute(text(
        "SELECT event_key, event_row_id, revision FROM knowledge_events WHERE NOT retracted"
        " AND event_row_id IS NOT NULL AND event_key = ANY(CAST(:keys AS varchar[]))"),
        {"keys": sorted({key for key in replies.values() if key})})).all()
    known = {row[0]: (row[1], row[2]) for row in rows}
    parents = {v.row_id: v for v in await load_views(s, [row[1] for row in rows], is_open) if isinstance(v, EventView)}
    contexts = await parent_contexts(s, parents)
    found: dict[int, Question | None] = {}
    for row_id, key in replies.items():
        parent_row, revision = known.get(key or "", (None, None))
        parent = parents.get(parent_row) if parent_row else None
        if parent is None or parent.ref.revision != revision:
            found[row_id] = None
            continue
        found[row_id] = Question(parent.ref, message_body(parent.text), contexts.get(parent.row_id, EventContext()))
    return found
