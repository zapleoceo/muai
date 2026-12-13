"""Миграция 073 на живом Postgres: планы опросов до/после и накат после прерывания.

Накат идёт настоящим scripts/apply_migration.sh; docker подменён обёрткой, которая
отдаёт его psql-вызовы тестовой базе. Прерывание — как в проде: чужая открытая
запись в events держит CONCURRENTLY, lock_timeout 5 с из миграции его обрывает.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = TEST_DB_URL.replace("+asyncpg", "")
VERA3 = Path(__file__).resolve().parents[2]
SCRIPT = VERA3 / "scripts" / "apply_migration.sh"
MIGRATION = VERA3 / "infra" / "migrations" / "073_events_poll_queue_indexes.sql"
VERSION = MIGRATION.stem
INDEXES = ("ix_events_media_pending", "ix_events_triage_error")
ROWS = 200_000

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]

# Копии запросов из media_worker/repository.py::_claim_batch и
# brain_triage/background_loops.py::_retry_failed_loop: там SQL собирается внутри
# функций и с параметрами, а здесь нужен ровно тот текст, что видит планировщик.
POLLS = {
    "media_claim": """
        UPDATE events SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb),
            '{media_next_retry_at}', to_jsonb((NOW() + make_interval(mins => 15))::text))
        WHERE id IN (
            SELECT id FROM events
            WHERE triage_status = 'media_pending'
              AND (metadata->>'media_next_retry_at' IS NULL
                   OR (metadata->>'media_next_retry_at')::timestamp < NOW())
            ORDER BY (metadata->>'media_kind' IN ('voice','audio')) DESC, id DESC
            FOR UPDATE SKIP LOCKED LIMIT 50)
        RETURNING id""",
    "error_schedule": """
        UPDATE events SET triage_next_retry_at = NOW() + interval '1 minute'
        WHERE triage_status = 'error' AND triage_next_retry_at IS NULL
        RETURNING id""",
    "error_release": """
        UPDATE events SET triage_status = 'pending',
          triage_retry_count = triage_retry_count + 1, triage_next_retry_at = NULL
        WHERE triage_status = 'error' AND triage_next_retry_at IS NOT NULL
          AND triage_next_retry_at < NOW()
        RETURNING id""",
}
EXPECTED_INDEX = {"media_claim": INDEXES[0], "error_schedule": INDEXES[1],
                  "error_release": INDEXES[1]}


@pytest_asyncio.fixture
async def conn(pg_schema_reset):
    import asyncpg
    from sqlalchemy.ext.asyncio import create_async_engine
    eng = create_async_engine(TEST_DB_URL)
    async with eng.begin() as c:
        await pg_schema_reset(c)
    await eng.dispose()
    db = await asyncpg.connect(DSN)
    await db.execute("""
        ALTER TABLE events ADD COLUMN IF NOT EXISTS triage_retry_count INT NOT NULL DEFAULT 0;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS triage_next_retry_at TIMESTAMP NULL;
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now(), note text);
    """)
    await db.execute("DELETE FROM schema_migrations WHERE version = $1", VERSION)
    await db.execute(f"""
        INSERT INTO events (source, source_event_id, category, content_text, entity_hints,
                            metadata, occurred_at, triage_status, triage_next_retry_at)
        SELECT 'telegram', g::text, 'generic', repeat('x', 200), '[]', '{{}}', now(),
               CASE WHEN g % 40000 = 0 THEN 'media_pending'
                    WHEN g % 30000 IN (0, 1) THEN 'error' ELSE 'done' END,
               CASE WHEN g % 30000 = 1 THEN now() - interval '1 hour' END
        FROM generate_series(1, {ROWS}) g;
        ANALYZE events;
    """)
    yield db
    await db.close()


def _walk(node: dict) -> list[dict]:
    return [node] + [n for child in node.get("Plans", []) for n in _walk(child)]


async def _explain(db, sql: str) -> dict:
    tr = db.transaction()
    await tr.start()
    try:
        raw = await db.fetchval(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}")
    finally:
        await tr.rollback()
    top = json.loads(raw)[0]
    nodes = _walk(top["Plan"])
    return {
        "ms": round(top["Execution Time"], 2),
        "buffers": top["Plan"].get("Shared Hit Blocks", 0) + top["Plan"].get("Shared Read Blocks", 0),
        "seq_scan": any(n["Node Type"] == "Seq Scan" and n.get("Relation Name") == "events"
                        for n in nodes),
        "indexes": sorted({n["Index Name"] for n in nodes if "Index Name" in n}),
    }


def _docker_stub(tmp_path: Path) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # apply_migration.sh зовёт `docker exec -i vera3-postgres psql -U vera -d vera …`;
    # первые семь аргументов — адрес контейнера, остальное отдаём psql как есть.
    (bindir / "docker").write_bytes(f'#!/bin/bash\nexec psql -X "{DSN}" "${{@:8}}"\n'.encode())
    (bindir / "docker").chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bindir.as_posix()}{os.pathsep}{env['PATH']}"
    return env


async def _apply(env: dict[str, str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "bash", str(SCRIPT), str(MIGRATION), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
    return proc.returncode, out.decode()


async def _index_state(db) -> dict[str, bool]:
    rows = await db.fetch(
        "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = ANY($1::text[])", list(INDEXES))
    return {r["relname"]: r["indisvalid"] for r in rows}


async def _recorded(db) -> bool:
    return await db.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version=$1)",
                             VERSION)


async def _interrupted_run(db, env: dict[str, str]) -> tuple[int, str]:
    """Открытая запись в events держит CONCURRENTLY, пока lock_timeout его не оборвёт."""
    import asyncpg
    writer = await asyncpg.connect(DSN)
    tr = writer.transaction()
    await tr.start()
    await writer.execute("UPDATE events SET importance = 1 WHERE id = 1")
    try:
        return await _apply(env)
    finally:
        await tr.rollback()
        await writer.close()


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"),
                    reason="нужен psql (в CI есть всегда)")
async def test_073_plans_and_recovery_after_interrupt(conn, tmp_path, request):
    env = _docker_stub(tmp_path)
    before = {name: await _explain(conn, sql) for name, sql in POLLS.items()}

    code, out = await _interrupted_run(conn, env)
    assert code != 0, out
    assert "lock timeout" in out, out
    assert await _index_state(conn) == {INDEXES[0]: False}
    assert not await _recorded(conn)

    code, out = await _apply(env)
    assert code == 1 and "невалидные индексы" in out, out
    assert await _index_state(conn) == {INDEXES[0]: False, INDEXES[1]: True}
    assert not await _recorded(conn)

    await conn.execute(f"DROP INDEX CONCURRENTLY {INDEXES[0]}")
    code, out = await _apply(env)
    assert code == 0 and f"готово: {VERSION}" in out, out
    assert await _index_state(conn) == {INDEXES[0]: True, INDEXES[1]: True}
    assert await _recorded(conn)

    code, out = await _apply(env)
    assert code == 0 and "уже применена" in out, out

    after = {name: await _explain(conn, sql) for name, sql in POLLS.items()}
    report = request.config.pluginmanager.get_plugin("terminalreporter")
    for name in POLLS:
        if report:
            report.write_line(f"\n073 {name} ({ROWS} rows): before {before[name]} -> after {after[name]}")
        assert before[name]["seq_scan"], before[name]
        assert not after[name]["seq_scan"], after[name]
        assert EXPECTED_INDEX[name] in after[name]["indexes"], after[name]
