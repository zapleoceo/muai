"""PostgreSQL: миграция 131. Накат, повторный накат, откат и снова накат."""
from __future__ import annotations

import json

import asyncpg
import pytest
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.office.name_book import executor_names, shown_name
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

UP, DOWN = "131_executor_names.sql", "rollback/131_executor_names.down.sql"


async def _book(conn: asyncpg.Connection) -> dict[str, dict]:
    return {r["id"]: json.loads(r["body"]) for r in await conn.fetch(
        "SELECT id, body FROM console_studio_items WHERE kind = 'executor_name'")}


@pytest.mark.asyncio
async def test_names_move_to_the_book_and_back(pg_schema_reset):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await register_instance(principal="claude", label="Финансы", session="Shared-Acer")
        await register_instance(principal="codex", label="Почта", session="shared-acer")
        await conn.execute("DELETE FROM console_studio_items")  # до наката книги нет
        async with get_session() as s:
            s.add(Item(kind="policy", id="other", body={"keep": 1}))
        expected = {"claude/shared-acer": {"label": "Финансы"}, "codex/shared-acer": {"label": "Почта"}}
        for _ in range(2):
            await conn.execute(_sql(UP))
            assert await _book(conn) == expected

        # то, что записал новый код, повторный накат не затирает
        await conn.execute("""UPDATE console_studio_items SET body = '{"label": "Счета", "place": "Acer"}'
                              WHERE id = 'claude/shared-acer'""")
        await conn.execute(_sql(UP))
        assert (await _book(conn))["claude/shared-acer"] == {"label": "Счета", "place": "Acer"}
        async with get_session() as s:
            names = await executor_names(s, utc_naive_now())
            assert await shown_name(s, "shared-acer") == names["shared-acer"] == "Неизвестный исполнитель"
        assert names["codex/shared-acer"] == "Codex, Acer: Почта"

        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
        await conn.execute("INSERT INTO schema_migrations (version) VALUES ('131_executor_names') ON CONFLICT DO NOTHING")
        await conn.execute(_sql(DOWN))
        assert await _book(conn) == {}
        assert await conn.fetchval("SELECT count(*) FROM console_studio_items WHERE kind = 'policy'") == 1
        assert not await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE version = '131_executor_names'")
        await conn.execute(_sql(UP))
        assert await _book(conn) == expected
    finally:
        await conn.close()
        await close_engine()
