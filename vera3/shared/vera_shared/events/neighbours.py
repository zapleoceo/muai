"""Соседние сообщения найденного события — тот же чат telegram, slack, whatsapp или zalo,
та же цепочка письма gmail (`metadata.thread_id`).

Поиск отдаёт отдельное сообщение, и на вопрос находится сам вопрос без ответа.
Соседи берутся из уже сохранённых событий: без LLM и без изменения ранжирования.
Они не шире самой выборки поиска: тот же аккаунт (для Slack это workspace), те же
фильтры запроса (период, люди, вид, источник) и та же видимость.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, DateTime, Select, and_, bindparam, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.ingest.envelope import message_body
from vera_shared.links.filters import EventFilter, build_where
from vera_shared.redact_view import redact_view
from vera_shared.telegram_peer import chat_filter, marked_chat_id

log = logging.getLogger(__name__)

#: Дальше этого соседнее сообщение — уже другой разговор.
WINDOW = timedelta(hours=24)
#: Цепочка письма — один разговор, ответ в ней может прийти через недели.
THREAD_WINDOW = timedelta(days=90)
#: Контекст получают только верхние попадания: ответ поиска читает агент.
MAX_HITS = 10
TEXT_CHARS = 240
TIMEOUT_SQL = text("SET LOCAL statement_timeout = '2s'")

# Выражения обязаны совпадать с индексом `ix_events_tg_chat_time`, а source —
# стоять литералом, иначе планировщик частичный индекс не возьмёт.
_TG_SOURCE = text("events.source = 'telegram'")
_SL_SOURCE = text("events.source = 'slack'")
# Выражения совпадают с индексами 097: ix_events_wa_chat_time, ix_events_gmail_thread_time.
_WA_SOURCE = text("events.source = 'whatsapp'")
_WA_CHAT = "events.metadata->>'chat_id' = :wa_chat"
# Личный Zalo — небольшой источник: хватает индекса (source, source_event_id).
_ZL_SOURCE = text("events.source = 'zalo'")
_ZL_CHAT = "events.metadata->>'chat_id' = :zl_chat"
_GM_SOURCE = text("events.source = 'gmail'")
_GM_THREAD = "events.metadata->>'thread_id' = :gm_thread"
_SL_CHANNEL = "CAST(events.metadata->>'channel_id' AS TEXT) = :channel"
_SL_THREAD = ("(CAST(events.metadata->>'thread_ts' AS TEXT) = :root "
              "OR CAST(events.metadata->>'ts' AS TEXT) = :root)")
#: Лента канала: без чужих тредов, но с ответами на само найденное сообщение.
_SL_FEED = ("(COALESCE(CAST(events.metadata->>'thread_ts' AS TEXT), '') "
            "IN ('', CAST(events.metadata->>'ts' AS TEXT), :ts))")


def window_for(source: str) -> timedelta:
    return THREAD_WINDOW if source == "gmail" else WINDOW


def chat_scope(source: str, meta: dict[str, Any]) -> list[ColumnElement] | None:
    """Условия «тот же чат» для события; None — у источника нет понятия чата."""
    if source == "whatsapp" and meta.get("chat_id"):
        return [_WA_SOURCE, text(_WA_CHAT).bindparams(wa_chat=str(meta["chat_id"]))]
    if source == "zalo" and meta.get("chat_id"):
        return [_ZL_SOURCE, text(_ZL_CHAT).bindparams(zl_chat=str(meta["chat_id"]))]
    if source == "gmail" and meta.get("thread_id"):
        return [_GM_SOURCE, text(_GM_THREAD).bindparams(gm_thread=str(meta["thread_id"]))]
    if source == "telegram" and meta.get("chat_id") is not None:
        key = marked_chat_id(meta)
        if key is None:
            return None
        sql, params = chat_filter(key)
        return [_TG_SOURCE, text(sql).bindparams(**params)]
    if source != "slack" or not meta.get("channel_id"):
        return None
    scope = [_SL_SOURCE, text(_SL_CHANNEL).bindparams(channel=str(meta["channel_id"]))]
    ts, root = str(meta.get("ts") or ""), str(meta.get("thread_ts") or "")
    if root and root != ts:
        return [*scope, text(_SL_THREAD).bindparams(root=root)]
    return [*scope, text(_SL_FEED).bindparams(ts=ts)]


def _filter_scope(flt: EventFilter | None, owner_id: int | None) -> list[ColumnElement]:
    """Фильтры запроса поиска — теми же условиями, что отбирали само попадание."""
    if flt is None or flt.empty:
        return []
    where, params = build_where(flt, owner_id, "events")
    binds = [bindparam(k, v, type_=DateTime) if k in ("f_start", "f_end") else bindparam(k, v)
             for k, v in params.items() if f":{k}" in where]
    return [text(f"({where})").bindparams(*binds)]


def visible(hit: EventRow) -> list[ColumnElement]:
    """Тот же аккаунт и та же видимость, что у выдачи поиска: скрытое и разговоры
    с Верой в неё не попадают; запись у ноутбука (`voice`) — попадает."""
    return [EventRow.account.is_not_distinct_from(hit.account),
            EventRow.triage_status != HIDDEN_STATUS,
            or_(EventRow.nature.is_(None), EventRow.nature != "conversation_with_me",
                and_(EventRow.source == "voice", EventRow.nature == "conversation_with_me"))]


def side_query(scope: list[ColumnElement], hit: EventRow, size: int, *, after: bool) -> Select:
    at, eid, window = EventRow.occurred_at, EventRow.id, window_for(hit.source)
    if after:
        bounds = [at >= hit.occurred_at, at <= hit.occurred_at + window,
                  or_(at > hit.occurred_at, eid > hit.id)]
        order = [at.asc(), eid.asc()]
    else:
        bounds = [at <= hit.occurred_at, at >= hit.occurred_at - window,
                  or_(at < hit.occurred_at, eid < hit.id)]
        order = [at.desc(), eid.desc()]
    return (select(EventRow)
            .where(*scope, *visible(hit), *bounds)
            .order_by(*order).limit(size))


def brief(row: EventRow, chars: int = TEXT_CHARS) -> dict[str, Any]:
    meta = row.metadata_ or {}
    body = " ".join(message_body(row.content_text).split())
    body = redact_view(body)
    if len(body) > chars:
        body = body[:chars - 1].rstrip() + "…"
    return {"event_id": row.id, "occurred_at": row.occurred_at.isoformat(),
            "author": meta.get("author_label") or meta.get("sender_username"), "text": body}


async def _around(s: AsyncSession, hit: EventRow, size: int,
                  filters: list[ColumnElement]) -> list[EventRow]:
    chat = chat_scope(hit.source, hit.metadata_ or {})
    if chat is None:
        return []
    scope = [*chat, *filters]
    before = (await s.scalars(side_query(scope, hit, size, after=False))).all()
    after = (await s.scalars(side_query(scope, hit, size, after=True))).all()
    return [*reversed(before), *after]


async def neighbours(event_ids: list[int], size: int, flt: EventFilter | None = None,
                     owner_id: int | None = None) -> dict[int, list[dict[str, Any]]]:
    """{event_id: соседи по времени}. Каждое сообщение — в выдаче один раз: само
    попадание и уже показанный сосед не повторяются. Не уложились в таймаут —
    отдаём, что успели: контекст дополняет поиск и не должен его ронять."""
    wanted = event_ids[:MAX_HITS]
    if size <= 0 or not wanted:
        return {}
    shown, found = set(event_ids), {}
    filters = _filter_scope(flt, owner_id)
    try:
        async with get_session() as s:
            if s.bind is not None and s.bind.dialect.name == "postgresql":
                await s.execute(TIMEOUT_SQL)
            rows = await s.scalars(select(EventRow).where(EventRow.id.in_(wanted)))
            hits = {row.id: row for row in rows}
            for event_id in wanted:
                if event_id not in hits:
                    continue
                around = [r for r in await _around(s, hits[event_id], size, filters) if r.id not in shown]
                if around:
                    shown.update(r.id for r in around)
                    found[event_id] = [brief(r) for r in around]
    except DBAPIError as e:
        log.warning("соседние сообщения не прочитаны: %s", type(e.orig or e).__name__)
    return found
