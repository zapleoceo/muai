"""PostgreSQL: миграция 132. Накат, повторный накат, запись кодом, откат и снова накат."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.office.executors.broker_scale_log import (
    KEEP,
    ScaleRecord,
    write_scale_records,
)

UP, DOWN = "132_broker_scale_log.sql", "rollback/132_broker_scale_log.down.sql"
COUNT = "SELECT count(*) FROM office_broker_scale_log"


@pytest.mark.asyncio
async def test_the_log_table_appears_is_written_and_goes(pg_schema_reset):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    now = datetime(2026, 12, 25, 3, 0, tzinfo=UTC)
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS office_broker_scale_log")  # таблицу создаёт миграция, не модель
        await conn.execute(_sql(UP))
        old, new = (ScaleRecord(at, "shadow", "broker-codex", 1, 0, False, ("замеров нет",), 1.5)
                    for at in (now - KEEP - timedelta(minutes=1), now))
        await write_scale_records([old, new], now)
        await conn.execute(_sql(UP))  # повтор ничего не стирает
        row = await conn.fetchrow("SELECT at, reasons->>0 AS why, left_5h FROM office_broker_scale_log")
        assert await conn.fetchval(COUNT) == 1
        assert (row["at"], row["why"], row["left_5h"]) == (now.replace(tzinfo=None), "замеров нет", None)

        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
        await conn.execute("INSERT INTO schema_migrations (version) VALUES ('132_broker_scale_log') ON CONFLICT DO NOTHING")
        await conn.execute(_sql(DOWN))
        assert await conn.fetchval("SELECT to_regclass('office_broker_scale_log')") is None
        assert not await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE version = '132_broker_scale_log'")
        await conn.execute(_sql(UP))
        assert await conn.fetchval(COUNT) == 0
    finally:
        await conn.close()
        await close_engine()
