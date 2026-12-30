"""Plans before/after migration 163 on synthetic data; actual finance repository on PG."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine

URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test"
)
ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "infra/migrations"
NAME = "163_slow_query_indexes"
INDEXES = (
    "ix_events_triage_unfinished",
    "ix_room_task_events_agent_session_at",
    "ix_events_tg_group_authors",
)
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RUN_INTEGRATION_TESTS"), reason="Requires CI PostgreSQL"
    ),
]


async def _run(db: asyncpg.Connection, filename: str) -> None:
    sql = re.sub(r"^(--|\\).*$", "", (MIGRATIONS / filename).read_text(), flags=re.M)
    for statement in filter(None, (part.strip() for part in sql.split(";"))):
        await db.execute(statement)


@pytest_asyncio.fixture
async def db(pg_schema_reset):
    engine = create_async_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    await engine.dispose()
    conn = await asyncpg.connect(URL.replace("+asyncpg", ""))
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version text PRIMARY KEY, applied_at timestamptz DEFAULT now(), note text)"
    )
    yield conn
    await conn.close()


async def _plan(db: asyncpg.Connection, sql: str) -> dict:
    return json.loads(
        await db.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql)
    )[0]


async def test_plans_repeat_apply_and_rollback(db, request):
    await db.execute("""
        INSERT INTO events (source, source_event_id, category, content_text, entity_hints,
                            metadata, occurred_at, triage_status)
        SELECT 'telegram', g::text, 'generic', repeat('x', 200), '[]',
               jsonb_build_object('chat_type', CASE WHEN g % 1000 = 0 THEN 'group' ELSE 'private' END,
                                  'chat_id', g::text, 'sender_id', g::text), now(),
               CASE WHEN g % 1000 = 0 THEN 'pending' ELSE 'done' END
        FROM generate_series(1, 30000) g;
        INSERT INTO room_task_events (room, task_id, kind, agent, session, at)
        SELECT 'main', 'fixture', 'progress', 'agent-' || (g % 1000),
               'session-' || (g % 1000), now() FROM generate_series(1, 30000) g;
        INSERT INTO usage_log (provider, model, capability, tokens_in, tokens_out,
                               cost_usd, success, created_at)
        SELECT 'fixture', 'fixture', 'chat', 0, 0, 1, true,
               current_date - (g % 1000) * interval '1 day'
        FROM generate_series(1, 30000) g;
        ANALYZE events; ANALYZE room_task_events; ANALYZE usage_log;
    """)
    await _run(db, "029_usage_log_created_at_index.sql")
    queries = (
        "SELECT count(*) FROM events WHERE triage_status='pending'",
        "SELECT * FROM room_task_events WHERE agent='agent-0' AND session='session-0' "
        "AND at >= now() - interval '1 hour' ORDER BY at",
        "SELECT DISTINCT metadata->>'chat_id', metadata->>'sender_id' FROM events "
        "WHERE source='telegram' AND metadata->>'chat_type' IN ('channel','chat','supergroup','group')",
    )
    before = [await _plan(db, sql) for sql in queries]
    await _run(db, NAME + ".sql")
    await _run(db, NAME + ".sql")
    after = [await _plan(db, sql) for sql in queries]
    for name, old, new in zip(INDEXES, before, after, strict=True):
        assert name not in json.dumps(old)
        assert name in json.dumps(new), new
    monitor = (ROOT / "scripts/vera3-monitor.sh").read_text()
    sql = re.search(r'spent_today=\$\(query "([^"]+)"\)', monitor)[1]
    old_sql = sql.replace(
        "created_at >= current_date AND created_at < current_date + interval '1 day'",
        "created_at::date = current_date",
    )
    assert await db.fetchval(sql) == await db.fetchval(old_sql) == 30
    usage_before, usage_after = await _plan(db, old_sql), await _plan(db, sql)
    assert "ix_usage_created_at" in json.dumps(usage_after), usage_after
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter:
        reporter.write_line(
            json.dumps(
                {
                    "before": before,
                    "after": after,
                    "usage_before": usage_before,
                    "usage_after": usage_after,
                }
            )
        )
    await _run(db, "rollback/" + NAME + ".down.sql")
    assert not await db.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_class WHERE relname=ANY($1))", list(INDEXES)
    )


async def test_finance_mark_is_period_bound_and_without_xmin(db, monkeypatch):
    from dashboard.console.finance import review_queue_repo
    from vera_shared.db import engine

    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    await db.execute("""
        INSERT INTO events (source, source_event_id, account, project, category,
                            content_text, entity_hints, metadata, occurred_at, triage_status)
        VALUES ('gmail', 'inside', 'fixture', 'personal', 'generic', 'Transaction 11 USD',
                '[]', '{}', '2026-12-15', 'done'),
               ('gmail', 'outside', 'fixture', 'personal', 'generic', 'Transaction 12 USD',
                '[]', '{}', '2026-11-15', 'done');
    """)
    await engine.close_engine()
    eng = await engine.init_engine(URL)
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(eng.sync_engine, "before_cursor_execute", record)
    try:
        mark = await review_queue_repo.letters_mark(
            datetime(2026, 12, 1), datetime(2027, 1, 1)
        )
        assert mark == (
            "1",
            str(
                await db.fetchval(
                    "SELECT id FROM events WHERE source_event_id='inside'"
                )
            ),
        )
        assert statements and all(
            "xmin" not in sql and "sum(" not in sql.lower() for sql in statements
        )
    finally:
        await engine.close_engine()
