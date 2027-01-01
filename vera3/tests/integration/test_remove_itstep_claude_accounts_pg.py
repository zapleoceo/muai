"""Migration 167 on Postgres: only the Claude IT STEP account leaves the registry, and the rollback returns it."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
FOLDER = Path(__file__).resolve().parents[2] / "infra" / "migrations"
NAME = "167_remove_itstep_claude_accounts"
ACCOUNTS = {
    "work-a": ("anthropic", "someone@itstep.org"),
    "work-b": ("claude", "Someone@ITSTEP.org"),
    "own": ("anthropic", "someone@example.com"),
    "codex": ("openai", "someone@itstep.org"),
}
READ = ("SELECT executor_id, account_provider, account_label, plan, limits::text, limits_source"
        " FROM office_executors ORDER BY executor_id")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


async def _run(db, name: str) -> None:
    lines = (FOLDER / name).read_text(encoding="utf-8").splitlines()
    await db.execute("\n".join(line for line in lines if not line.startswith("\\")))


@pytest_asyncio.fixture
async def db(pg_schema_reset):
    import asyncpg
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from vera_shared.db.engine import close_engine
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

    await close_engine()
    eng = create_async_engine(TEST_DB_URL)
    async with eng.begin() as conn:
        await pg_schema_reset(conn)
    async with AsyncSession(eng) as s:
        for ident in ACCOUNTS:
            s.add(RoomLeaseInstanceRow(instance_id=ident, principal="claude", secret_sha256="0" * 64))
        await s.flush()
        for ident, (provider, label) in ACCOUNTS.items():
            s.add(OfficeExecutorRow(executor_id=ident, principal="claude", runtime="Room MCP", machine="Acer",
                                    account_provider=provider, account_label=label, plan="Team",
                                    limits=[{"window": "week", "percent_used": 10}], limits_source="get_usage"))
        await s.commit()
    await eng.dispose()
    conn = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", ""))
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                       "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())")
    await conn.execute("DROP TABLE IF EXISTS office_executor_account_backup")
    yield conn
    await conn.execute("DROP TABLE IF EXISTS office_executor_account_backup")
    await conn.execute("DELETE FROM schema_migrations WHERE version = $1", NAME)
    await conn.close()


async def _rows(db) -> dict[str, tuple]:
    return {row["executor_id"]: tuple(row.values())[1:] for row in await db.fetch(READ)}


async def test_only_the_claude_itstep_account_is_cleared_and_the_rollback_returns_it(db):
    before = await _rows(db)
    await _run(db, f"{NAME}.sql")
    await _run(db, f"{NAME}.sql")  # a second run keeps the first copy
    after = await _rows(db)
    assert set(after) == set(ACCOUNTS)  # registrations stay
    assert after["work-a"] == after["work-b"] == (None,) * 5
    assert after["own"] == before["own"] and after["codex"] == before["codex"]
    assert await db.fetchval("SELECT count(*) FROM office_executor_account_backup") == 2

    await _run(db, f"rollback/{NAME}.down.sql")
    assert await _rows(db) == before
    assert await db.fetchval("SELECT count(*) FROM schema_migrations WHERE version = $1", NAME) == 1


async def test_rollback_keeps_what_a_new_connection_reported(db):
    await _run(db, f"{NAME}.sql")
    await db.execute("UPDATE office_executors SET epoch = epoch + 1 WHERE executor_id = 'work-a'")
    await db.execute("UPDATE office_executors SET account_label = 'new@example.com' WHERE executor_id = 'work-b'")
    await _run(db, f"rollback/{NAME}.down.sql")
    after = await _rows(db)
    assert after["work-a"][1] is None and after["work-b"][1] == "new@example.com"
