"""Миграция 079 на живом Postgres (изолированная схема).

Идемпотентна; старые события остаются NULL, старые гранты получают 'agent'; CHECK держит
четыре рода и после повторного наката; record_event пишет род через ORM в эту колонку.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.room.source_kind import SERVICE, writing_as
from vera_shared.room.task_events import record_event

MIGRATION = (Path(__file__).resolve().parents[2]
             / "infra/migrations/079_room_event_source_kind.sql")
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]

# Таблицы до 079 в объёме, который она трогает (полная DDL — 047/048/067).
BEFORE = """
CREATE TABLE schema_migrations (version text PRIMARY KEY, note text,
                                applied_at timestamp DEFAULT now());
CREATE TABLE room_task_events (
    id BIGSERIAL PRIMARY KEY, room VARCHAR(64) NOT NULL, task_id VARCHAR(128) NOT NULL,
    at TIMESTAMP NOT NULL DEFAULT now(), kind VARCHAR(32) NOT NULL, agent VARCHAR(64),
    session VARCHAR(128), account VARCHAR(64), fencing_token BIGINT, text TEXT, data JSONB);
CREATE TABLE room_oauth_grants (
    token_hash VARCHAR(64) PRIMARY KEY, kind VARCHAR(16) NOT NULL,
    client_id VARCHAR(512) NOT NULL, actor VARCHAR(64), data_json TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL, family_id VARCHAR(64));
INSERT INTO room_task_events (room, task_id, kind, agent) VALUES ('main', 'T-1', 'created', 'e2e-x');
INSERT INTO room_oauth_grants (token_hash, kind, client_id, actor, data_json, expires_at)
VALUES ('h1', 'access', 'c1', 'dot', '{}', now() + interval '1 hour');
"""


def _sql() -> str:
    return "\n".join(ln for ln in MIGRATION.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))


@pytest_asyncio.fixture
async def db():
    schema = "source_kind_" + uuid.uuid4().hex
    c = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await c.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    try:
        await c.execute(BEFORE)
        await c.execute(_sql())
        yield c, schema
    finally:
        await c.execute(f"DROP SCHEMA {schema} CASCADE")
        await c.close()


async def test_migration_is_idempotent_and_keeps_old_rows(db):
    c, _ = db
    await c.execute(_sql())
    assert await c.fetchval("SELECT source_kind FROM room_task_events") is None
    assert await c.fetchval("SELECT source_kind FROM room_oauth_grants") == "agent"
    assert await c.fetchval("SELECT count(*) FROM schema_migrations "
                            "WHERE version = '079_room_event_source_kind'") == 1
    # по conrelid, как в самой 079: имя ограничения не уникально между схемами, а без
    # DISTINCT дубль в нужной схеме виден как лишняя строка
    valid = await c.fetch(
        "SELECT conname, convalidated FROM pg_constraint "
        "WHERE conname LIKE 'ck_%_source_kind' AND conrelid IN "
        "('room_task_events'::regclass, 'room_oauth_grants'::regclass) ORDER BY 1")
    assert [(r["conname"], r["convalidated"]) for r in valid] == [
        ("ck_room_oauth_grants_source_kind", True), ("ck_room_task_events_source_kind", True)]


async def test_check_holds_the_four_kinds(db):
    c, _ = db
    for kind in ("human", "agent", "service", "test"):
        await c.execute("INSERT INTO room_task_events (room, task_id, kind, source_kind) "
                        "VALUES ('main', 'T-2', 'progress', $1)", kind)
    with pytest.raises(asyncpg.CheckViolationError):
        await c.execute("INSERT INTO room_task_events (room, task_id, kind, source_kind) "
                        "VALUES ('main', 'T-2', 'progress', 'robot')")
    with pytest.raises(asyncpg.CheckViolationError):
        await c.execute("UPDATE room_oauth_grants SET source_kind = 'robot'")
    with pytest.raises(asyncpg.NotNullViolationError):
        await c.execute("UPDATE room_oauth_grants SET source_kind = NULL")


async def test_record_event_writes_the_kind_through_the_orm(db, monkeypatch):
    c, schema = db
    from vera_shared.room import task_events

    async def no_outbox(_db, _row) -> None:
        return None

    monkeypatch.setattr(task_events, "enqueue_task_event", no_outbox)
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with async_sessionmaker(engine, expire_on_commit=False).begin() as s:
            with writing_as(SERVICE):
                await record_event(s, room="main", task_id="T-3", kind="progress", agent="w")
    finally:
        await engine.dispose()
    assert await c.fetchval("SELECT source_kind FROM room_task_events "
                            "WHERE task_id = 'T-3'") == "service"
