"""Запросы Wiki: связи графа, действующие факты и имена карточек. Решает и показывает `wiki`."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.facts import LIVE

_EVENT = ("e.id AS event_id, e.source, e.account, e.metadata->>'board_id' AS board, e.occurred_at, "
          "e.triage_status AS event_status")
_RELATIONS = f"""
SELECT r.id, r.subject_entity_id AS subject, r.object_entity_id AS object, r.predicate, r.fact, {_EVENT}
FROM relationships r LEFT JOIN events e ON e.id = r.derived_from_event_id WHERE r.is_current"""
# Ревизия факта и события должна совпадать: иначе ссылка вела бы к тексту, в котором этого факта уже нет.
# Выводы (`derived_from`) опираются ещё и на чужие источники, поэтому без их проверки не показываются.
_FACTS = f"""
SELECT f.fact_id, f.entity_id, f.attribute, f.value, f.unit, f.status, {_EVENT}
FROM knowledge_facts f JOIN knowledge_events k ON k.event_key = f.event_key
LEFT JOIN events e ON e.id = k.event_row_id AND NOT k.retracted AND k.revision = f.revision
WHERE f.current AND f.status IN :live AND CAST(f.derived_from AS text) = '[]'"""


async def load_relations(s: AsyncSession) -> Sequence[Any]:
    """Действующие связи; у связи без события поля события пусты."""
    return (await s.execute(text(_RELATIONS))).mappings().all()


async def load_facts(s: AsyncSession) -> Sequence[Any]:
    """Действующие факты; поля события пусты, если оно отозвано или изменилось."""
    query = text(_FACTS).bindparams(bindparam("live", expanding=True))
    return (await s.execute(query, {"live": sorted(map(str, LIVE))})).mappings().all()


async def load_cards(s: AsyncSession) -> Sequence[Any]:
    return (await s.execute(text("SELECT id, name, type FROM entities"))).all()
