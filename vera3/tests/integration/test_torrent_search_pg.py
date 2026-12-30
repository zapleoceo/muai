from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest


@pytest.mark.asyncio
async def test_register_torrent_twice() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires PostgreSQL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"
    try:
        # Temporary tables shadow real tables for the complete migration replay.
        await conn.execute("""
            CREATE TEMP TABLE hub_upstreams (
                project text, slug text, title text, transport text, url text,
                auth_kind text, enabled boolean, timeout_s int, max_concurrency int,
                UNIQUE (project, slug)
            );
            CREATE TEMP TABLE schema_migrations (version text);
        """)
        for file in ("159_torrent_sources.sql", "159_torrent_sources.sql"):
            sql = (migrations / file).read_text()
            await conn.execute("\n".join(s for s in sql.splitlines() if not s.startswith("\\")))
        for file in ("157_torrent_search.sql", "157_torrent_search.sql",
                     "rollback/157_torrent_search.down.sql"):
            sql = (migrations / file).read_text()
            await conn.execute("\n".join(s for s in sql.splitlines() if not s.startswith("\\")))
            count = await conn.fetchval("SELECT count(*) FROM pg_temp.hub_upstreams")
            assert count == (0 if "rollback" in file else 1)
    finally:
        await conn.close()
