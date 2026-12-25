"""Запросы Wiki: связи графа, действующие факты и имена карточек. Решает и показывает `wiki`."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.facts import FactStatus

_EVENT = ("e.id AS event_id, e.source, e.account, e.metadata->>'board_id' AS board, e.occurred_at, "
          "e.triage_status AS event_status")
_PERSONAL = ("EXISTS (SELECT 1 FROM inbox_items i WHERE i.source_kind = 'event' AND i.personal"
             " AND i.source_ref = CAST({}.id AS text))")
_RELATIONS = f"""
SELECT r.id, r.subject_entity_id AS subject, r.object_entity_id AS object, r.predicate, r.fact, {_EVENT}
FROM relationships r LEFT JOIN events e ON e.id = r.derived_from_event_id WHERE r.is_current"""
# Ревизия факта и события должна совпадать: иначе ссылка вела бы к тексту, в котором этого факта уже нет.
# Ответ без своего вопроса ничего не значит, поэтому он закрывается вместе с вопросом.
# Выводы (`derived_from`) опираются ещё и на чужие источники, поэтому без их проверки не показываются.
_FACTS = f"""
SELECT f.fact_id, f.version, f.entity_id, f.attribute, f.value, f.unit, f.status, {_EVENT},
       e.project, {_PERSONAL.format("e")} AS personal,
       f.question_key IS NOT NULL AS asked, q.id AS question_id, q.source AS question_source,
       q.account AS question_account, q.metadata->>'board_id' AS question_board,
       q.triage_status AS question_status, q.occurred_at AS question_at,
       q.project AS question_project, {_PERSONAL.format("q")} AS question_personal
FROM knowledge_facts f JOIN knowledge_events k ON k.event_key = f.event_key
LEFT JOIN events e ON e.id = k.event_row_id AND NOT k.retracted AND k.revision = f.revision
LEFT JOIN knowledge_events a ON a.event_key = f.question_key
LEFT JOIN events q ON q.id = a.event_row_id AND NOT a.retracted AND a.revision = f.question_revision
WHERE f.current AND f.status IN :statuses AND CAST(f.derived_from AS text) = '[]'"""


async def load_relations(s: AsyncSession) -> Sequence[Any]:
    """Действующие связи; у связи без события поля события пусты."""
    return (await s.execute(text(_RELATIONS))).mappings().all()


async def load_facts(s: AsyncSession, *statuses: FactStatus) -> Sequence[Any]:
    """Действующие факты в этих состояниях; поля события и вопроса пусты, если те отозваны или изменились."""
    query = text(_FACTS).bindparams(bindparam("statuses", expanding=True))
    return (await s.execute(query, {"statuses": [str(status) for status in statuses]})).mappings().all()


async def load_cards(s: AsyncSession) -> Sequence[Any]:
    return (await s.execute(text("SELECT id, name, type FROM entities"))).all()
