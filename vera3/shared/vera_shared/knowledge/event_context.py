"""Проект и автор события: по ним выбирается тема факта."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import BigInteger, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.entity_keys import entity_of
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.facts import Fact

# Пустая отметка Входящих читается как личное, так решено в миграции 124.
_CONTEXT = text("""
SELECT e.id, e.project, (SELECT CASE WHEN min(a.entity_id) = max(a.entity_id) THEN min(a.entity_id) END
    FROM event_entities a WHERE a.event_id = e.id AND a.role = 'author' AND a.scope_ok) AS author,
    EXISTS (SELECT 1 FROM inbox_items i WHERE i.source_kind = 'event' AND i.source_ref = CAST(e.id AS text)
        AND i.personal IS NOT FALSE) AS personal
FROM events e WHERE e.id IN :ids""").bindparams(bindparam("ids", type_=BigInteger, expanding=True))


async def load_contexts(s: AsyncSession, row_ids: Iterable[int]) -> dict[int, EventContext]:
    rows = await s.execute(_CONTEXT, {"ids": list(row_ids)})
    return {row[0]: EventContext(row[1], row[2], row[3]) for row in rows}


async def same_author(s: AsyncSession, row_id: int, facts: Iterable[Fact]) -> bool:
    """Пока факт разбирали, слияние или его отмена могли отдать событие другой карточке. Замок держит вызывающий."""
    cards = {entity_of(fact.author) for fact in facts} - {None}
    if not cards:
        return True
    context = (await load_contexts(s, [row_id])).get(row_id, EventContext())
    return cards == {context.author}
