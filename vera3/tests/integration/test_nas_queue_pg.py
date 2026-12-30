from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest


@pytest.mark.asyncio
async def test_nas_queue_migration_replay_and_safe_rollback() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires PostgreSQL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"

    async def apply(file: str) -> None:
        sql = (migrations / file).read_text()
        await conn.execute("\n".join(line for line in sql.splitlines() if not line.startswith("\\")))

    try:
        await conn.execute("CREATE TEMP TABLE schema_migrations(version text)")
        await conn.execute("SET search_path = pg_temp")
        await apply("160_nas_queue.sql")
        await apply("160_nas_queue.sql")
        await conn.execute("INSERT INTO nas_delivery(torrent_url) VALUES ('fixture')")
        with pytest.raises(asyncpg.RaiseError):
            await apply("rollback/160_nas_queue.down.sql")
        await conn.execute("ROLLBACK")
        assert await conn.fetchval("SELECT status FROM nas_delivery") == "queued"
        await conn.execute("TRUNCATE nas_delivery")
        await apply("rollback/160_nas_queue.down.sql")
        assert await conn.fetchval("SELECT to_regclass('pg_temp.nas_delivery')") is None
    finally:
        await conn.close()
