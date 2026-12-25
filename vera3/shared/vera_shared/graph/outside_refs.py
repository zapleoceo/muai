"""Есть ли на карточку ссылки вне графа. Автопроход такие пары не сливает, решает человек или агент;
при слиянии ссылки переносит `merge_outside`."""
from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.entity_keys import entity_key

_QUERIES = {
    "knowledge_facts": "SELECT 1 FROM knowledge_facts WHERE entity_id = :key OR author = :key LIMIT 1",
    "fin_parties": "SELECT 1 FROM fin_parties WHERE entity_id = :id LIMIT 1",
    "inbox_items": "SELECT 1 FROM inbox_items WHERE counterparty_entity_id = :id LIMIT 1",
}


async def existing_tables(s: AsyncSession) -> set[str]:
    """Таблицы `fin_*` и `knowledge_*` живут вне моделей: до наката миграции их нет."""
    return set(await (await s.connection()).run_sync(lambda c: inspect(c).get_table_names()))


async def referenced_outside(s: AsyncSession, entity_id: int) -> bool:
    """На карточку ссылаются факты, контрагент Финансов или входящее. Только чтение."""
    tables = await existing_tables(s)
    params = {"key": entity_key(entity_id), "id": entity_id}
    for table, query in _QUERIES.items():
        if table in tables:
            used = {k: v for k, v in params.items() if f":{k}" in query}
            if (await s.execute(text(query), used)).first():
                return True
    return False
