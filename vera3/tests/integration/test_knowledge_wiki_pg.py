"""Wiki на Postgres: запросы идут по настоящим таблицам миграции 129, а не по их копии в SQLite."""
from __future__ import annotations

import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import add_event, knowledge_base
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.processing import claim_items, finish_item
from vera_shared.knowledge.wiki import load_wiki
from wiki_kit import add_entity, add_relation

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


async def test_facts_and_relations_follow_their_events(db):
    anna, boris = await add_entity("Анна Примерова"), await add_entity("Борис Образцов")
    row = await add_event(db, "a")
    await add_relation(anna, boris, row, "Анна руководит Борисом")
    await add_relation(boris, anna, None, "без события")
    await run_pass(10)
    [item] = await claim_items(10)
    assert await finish_item(item, [Fact(entity_key(anna), "решение", "Новая смена", "Вера", item.mutation.ref)])
    await db.execute("UPDATE knowledge_facts SET status = 'confirmed'")

    async def shown() -> tuple[set[str], int, int]:
        wiki = await load_wiki()
        return {st.text for topic in wiki.topics for st in topic.statements}, wiki.unsourced, wiki.closed

    assert await shown() == ({"Анна руководит Борисом", "Новая смена"}, 1, 0)
    await db.execute("UPDATE events SET content_text = 'Другой текст' WHERE id = $1", row)
    await run_pass(10)
    assert await shown() == ({"Анна руководит Борисом"}, 1, 1), "факт прежней ревизии закрыт, связь осталась"
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", row)
    assert await shown() == (set(), 1, 2)
