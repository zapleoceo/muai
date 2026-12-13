"""Сколько сообщений человек написал за период — тем же отбором, что `recent_events`.

Счёт идёт по индексу связей (`event_entities`, роль автора), а не по сырому
`metadata.sender_id`: условие берётся из `build_where`, поэтому в счёт не попадает
ничего, чего вызывающий не получил бы списком через `recent_events(author_ids=…,
kind="message")` — скрытые события, связи вне области (`scope_ok=false`), письма и звонки.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.links.filters import EventFilter, build_where

log = logging.getLogger(__name__)

MESSAGE_KIND = "message"


async def authored_messages_count(entity_id: int, since: datetime) -> int:
    where, params = build_where(
        EventFilter(author_ids=(entity_id,), kind=MESSAGE_KIND, start=since), None)
    sql = f"SELECT COUNT(*) FROM events WHERE {not_hidden_sql('events')} AND {where}"  # noqa: S608
    async with get_session() as s:
        try:
            return (await s.execute(text(sql), params)).scalar() or 0
        except DBAPIError as e:
            log.warning("event_entities не прочитана (миграция 042?): %s", e)
            return 0
