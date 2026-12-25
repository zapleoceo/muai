"""База с миграцией 129 и синтетические события для тестов очереди знаний на Postgres."""
from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

# Регистрирует модели до create_all.
from vera_shared.knowledge import processing  # noqa: F401
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.stats import read_stats

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = TEST_DB_URL.replace("+asyncpg", "")
MIGRATIONS = Path(__file__).resolve().parents[1] / "infra" / "migrations"
UP, DOWN = "129_knowledge_queue.sql", "rollback/129_knowledge_queue.down.sql"
FACTS_INDEX = "135_knowledge_facts_index.sql"
FACTS_PASS, FACTS_PASS_DOWN = "150_knowledge_facts_pass.sql", "rollback/150_knowledge_facts_pass.down.sql"
SECRET_TEXT = "Договорились встретиться у синего фонтана в четверг"
MAILBOX = "box@example.org"


async def run_sql(db: Any, name: str) -> None:
    lines = (MIGRATIONS / name).read_text(encoding="utf-8").splitlines()
    await db.execute("\n".join(line for line in lines if not line.startswith("\\")))


@asynccontextmanager
async def knowledge_base(monkeypatch: Any, reset: Any) -> AsyncIterator[Any]:
    import asyncpg
    from vera_shared.db.engine import close_engine, init_engine

    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("TELEGRAM_PHONE", "")
    await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await reset(conn)
    db = await asyncpg.connect(DSN)
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                         "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())")
        await run_sql(db, DOWN)
        await run_sql(db, UP)
        await run_sql(db, FACTS_INDEX)
        await db.execute("DROP TABLE IF EXISTS knowledge_fact_runs")
        await run_sql(db, FACTS_PASS)
        yield db
    finally:
        await run_sql(db, DOWN)
        await db.close()
        await close_engine()


async def add_event(db: Any, key: str, text: str = SECRET_TEXT, *, source: str = "vera_chat",
                    account: str | None = "dima", status: str = "done", project: str | None = None,
                    metadata: dict[str, Any] | None = None) -> int:
    return await db.fetchval(
        "INSERT INTO events (source, source_event_id, account, category, content_text, entity_hints, metadata,"
        " occurred_at, triage_status, importance, project)"
        " VALUES ($1, $2, $3, 'generic', $4, '[]', $5::jsonb, $6, $7, 40, $8) RETURNING id",
        source, key, account, text, json.dumps(metadata or {}), datetime(2026, 12, 1), status, project)


async def add_mailbox(db: Any, email: str = MAILBOX, *, active: bool = True, stale: bool = False) -> None:
    await db.execute(
        "INSERT INTO gmail_accounts (email, refresh_token_enc, is_active, include_automated, needs_reauth)"
        " VALUES ($1, 'x', $2, false, $3)", email, active, stale)


async def forget_changes(db: Any) -> None:
    """События как будто были до миграции: их видит только проход архива."""
    await db.execute("DELETE FROM knowledge_changes")


async def queue_rows(db: Any) -> list[tuple[str, int, str, str]]:
    return [tuple(row) for row in await db.fetch(
        "SELECT e.event_id, q.seq, q.change, q.status FROM knowledge_queue q"
        " JOIN knowledge_events e ON e.event_key = q.event_key ORDER BY e.event_id, q.seq")]


async def add_board(db: Any, board: str, *, active: bool = True) -> None:
    await db.execute("INSERT INTO trello_boards (board_id, name, is_active) VALUES ($1, '', $2)", board, active)


async def break_journal(db: Any) -> None:
    await db.execute("ALTER TABLE knowledge_changes ADD CONSTRAINT broken CHECK (false) NOT VALID")


async def mend_journal(db: Any) -> None:
    await db.execute("ALTER TABLE knowledge_changes DROP CONSTRAINT broken")


async def drain() -> None:
    while (report := await run_pass(100)) and report.busy:
        pass


async def recover_journal() -> None:
    """Перечитывание ждёт конца всех транзакций сервера, в том числе соседних тестов."""
    for _ in range(100):
        await run_pass(100)
        if not (await read_stats()).recovering:
            break
        await asyncio.sleep(0.1)
    await drain()
    assert not (await read_stats()).recovering
