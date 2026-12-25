"""PostgreSQL: миграция 142. Накат, повтор, запись и отмена кодом, откат и снова накат."""
from __future__ import annotations

import asyncio

import asyncpg
import pytest
from sqlalchemy import select
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.llm import agent_registry, prompt_choice

UP, DOWN = "142_prompt_history.sql", "rollback/142_prompt_history.down.sql"
COUNT = "SELECT count(*) FROM console_prompt_history"


@pytest.mark.asyncio
async def test_history_table_keeps_versions_and_rolls_back(pg_schema_reset):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS console_prompt_history")  # таблицу создаёт миграция, не модель
        await conn.execute(_sql(UP))
        saves = [agent_registry.save_prompt("translate", text, 0) for text in ("Первый", "Второй")]
        results = await asyncio.gather(*saves, return_exceptions=True)
        assert sum(isinstance(r, RuntimeError) for r in results) == 1  # победила одна правка
        winner = next(r["prompt"] for r in results if isinstance(r, dict))
        assert await conn.fetchval("SELECT prompt FROM console_prompt_history WHERE version = 1") == winner
        await conn.execute(_sql(UP))  # повтор ничего не стирает
        assert await conn.fetchval(COUNT) == 2
        await prompt_choice.choose_prompt("tool", "translate", "undo", 1)
        restored = await agent_registry.get_agent("translate")
        assert restored["prompt"] == agent_registry.TEMPLATES["translate"]

        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
        await conn.execute("INSERT INTO schema_migrations (version) VALUES ('142_prompt_history') ON CONFLICT DO NOTHING")
        await conn.execute(_sql(DOWN))
        assert await conn.fetchval("SELECT to_regclass('console_prompt_history')") is None
        assert not await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE version = '142_prompt_history'")
        assert (await agent_registry.get_agent("translate"))["version"] == 2  # действующий текст на месте
        await conn.execute(_sql(UP))
        assert await conn.fetchval(COUNT) == 0
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_combined_and_plain_edits_lock_in_one_order(pg_schema_reset):
    """Строка промпта, потом история. При обратном порядке Postgres обрывал одну из правок взаимной блокировкой."""
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    doc, plain = agent_registry.Document, None
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await agent_registry.save_prompt("translate", "Первый", 0)
        async with get_session() as db:  # save_combined начинает с блокировки строки
            await db.execute(select(doc.body).where(
                doc.kind == agent_registry.KIND, doc.id == "translate").with_for_update())
            plain = asyncio.create_task(agent_registry.save_prompt("translate", "Обычная", 1))
            async with asyncio.timeout(10):
                while not await conn.fetchval("SELECT count(*) FROM pg_locks WHERE NOT granted"):
                    await asyncio.sleep(0.05)
            await agent_registry.save_prompt("translate", "Общая", 1, session=db)
        with pytest.raises(RuntimeError, match="Prompt changed"):
            await plain
        assert (await agent_registry.get_agent("translate"))["prompt"] == "Общая"
    finally:
        if plain and not plain.done():
            plain.cancel()
        await conn.close()
        await close_engine()
