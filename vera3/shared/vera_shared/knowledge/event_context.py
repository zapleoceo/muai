"""Проект и автор события: по ним выбирается тема факта."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import BigInteger, Boolean, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.entity_keys import entity_of
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.personal_events import explicitly_personal
from vera_shared.projects.rules import BEER_AI
from vera_shared.projects.telegram_binding import verified_events

# Пустая отметка Входящих читается как личное (миграция 124). Одно исключение — `unmarked_is_work`: штатный разбор
# по правилам берёт такую запись как рабочую (решение владельца 27.12.2026).
_CONTEXT = text("""
SELECT e.id, e.project, (SELECT CASE WHEN min(a.entity_id) = max(a.entity_id) THEN min(a.entity_id) END
    FROM event_entities a WHERE a.event_id = e.id AND a.role = 'author' AND a.scope_ok) AS author,
    EXISTS (SELECT 1 FROM inbox_items i WHERE i.source_kind = 'event' AND i.source_ref = CAST(e.id AS text)
        AND (i.personal IS TRUE OR (:strict AND i.personal IS NULL))) AS personal
FROM events e WHERE e.id IN :ids""").bindparams(bindparam("ids", type_=BigInteger, expanding=True),
    bindparam("strict", type_=Boolean))


async def load_contexts(s: AsyncSession, row_ids: Iterable[int], *,
                        unmarked_is_work: bool = False) -> dict[int, EventContext]:
    """`unmarked_is_work` — только цикл правил и его факты. Личное тогда ищется и рядом с записью
    (`explicitly_personal`): пустой отметки для этого мало."""
    ids = list(row_ids)
    if not ids:
        return {}
    rows = (await s.execute(_CONTEXT, {"ids": ids, "strict": not unmarked_is_work})).all()
    named = await explicitly_personal(s, ids) if unmarked_is_work else set()
    bound = [row[0] for row in rows if (row[1] or "").strip().casefold() == BEER_AI]
    if bound:
        # A missing or revoked binding must not redirect the same fact to an author's page.
        named.update(set(bound) - await verified_events(s, bound))
    return {row[0]: EventContext(row[1], row[2], bool(row[3]) or row[0] in named) for row in rows}


async def same_author(s: AsyncSession, row_id: int, facts: Iterable[Fact]) -> bool:
    """Пока факт разбирали, слияние или его отмена могли отдать событие другой карточке. Замок держит вызывающий."""
    cards = {entity_of(fact.author) for fact in facts} - {None}
    if not cards:
        return True
    context = (await load_contexts(s, [row_id])).get(row_id, EventContext())
    return cards == {context.author}
