"""Проект и автор события: по ним выбирается тема факта."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import BigInteger, Boolean, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.entity_keys import entity_of
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.personal_events import explicitly_personal

# Личное для разбора фактов только явное: запись без отметки разбирается как рабочая (решение владельца 27.12.2026).
# Доступ на чтение это не меняет: там пустая отметка по-прежнему закрывает (миграция 124, `origins`, `privacy`).
_CONTEXT = text("""
SELECT e.id, e.project, (SELECT CASE WHEN min(a.entity_id) = max(a.entity_id) THEN min(a.entity_id) END
    FROM event_entities a WHERE a.event_id = e.id AND a.role = 'author' AND a.scope_ok) AS author,
    EXISTS (SELECT 1 FROM inbox_items i WHERE i.source_kind = 'event' AND i.source_ref = CAST(e.id AS text)
        AND (i.personal IS TRUE OR (:strict AND i.personal IS NULL))) AS personal
FROM events e WHERE e.id IN :ids""").bindparams(bindparam("ids", type_=BigInteger, expanding=True),
    bindparam("strict", type_=Boolean))


async def load_contexts(s: AsyncSession, row_ids: Iterable[int], *,
                        unmarked_is_personal: bool = False) -> dict[int, EventContext]:
    """`unmarked_is_personal` — для тех, кому нужно строгое правило доступа, а не правило разбора фактов.

    Разбору фактов личное называют и карточка Офиса, диспетчер или ответ (`explicitly_personal`)."""
    ids = list(row_ids)
    if not ids:
        return {}
    rows = (await s.execute(_CONTEXT, {"ids": ids, "strict": unmarked_is_personal})).all()
    named = set() if unmarked_is_personal else await explicitly_personal(s, ids)
    return {row[0]: EventContext(row[1], row[2], bool(row[3]) or row[0] in named) for row in rows}


async def same_author(s: AsyncSession, row_id: int, facts: Iterable[Fact]) -> bool:
    """Пока факт разбирали, слияние или его отмена могли отдать событие другой карточке. Замок держит вызывающий."""
    cards = {entity_of(fact.author) for fact in facts} - {None}
    if not cards:
        return True
    context = (await load_contexts(s, [row_id])).get(row_id, EventContext())
    return cards == {context.author}
