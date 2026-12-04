"""PostgreSQL-only closure outbox contract. All tables live in an isolated temporary schema."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio
from bot_telegram import office_notice_worker as w
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.room import office_notice as n

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/065_office_notice.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


@pytest_asyncio.fixture
async def db(monkeypatch):
    schema = "notice_" + uuid.uuid4().hex
    c = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await c.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(n, "get_session", session)
    try:
        await c.execute("""
            CREATE TABLE room_task_events(id bigserial primary key, at timestamp default
                (now() at time zone 'UTC'), room text default 'main', task_id text,
                kind text default 'done', data jsonb default '{}');
            CREATE TABLE room_tasks(room text default 'main', task_id text, title text default 'QA',
                status text default 'done', refs jsonb default '[]');
            CREATE TABLE voice_command_queue(task_id text);
            INSERT INTO room_tasks(task_id) VALUES('before');
            INSERT INTO room_task_events(task_id) VALUES('before');
        """)
        await c.execute(MIGRATION.read_text())
        yield c
    finally:
        await engine.dispose()
        await c.execute(f"DROP SCHEMA {schema} CASCADE")
        await c.close()


async def _add(c, task="sample"):
    await c.execute("INSERT INTO room_tasks(task_id) VALUES($1)", task)
    return await c.fetchval("INSERT INTO room_task_events(task_id) VALUES($1) RETURNING id", task)


async def _manage(e, action="allow", **kw):
    return await n.manage_notice(**({"agent": "dot", "task_id": "sample", "event_id": e,
                                     "action": action, "result": "Виправлено", "check": "Відкрити",
                                     "start": "невідомо", "spent": "невідомо"} | kw))


async def test_future_ordinary_only_and_rollback(db):
    assert not await db.fetch("SELECT * FROM office_notice")
    await _add(db, "help-fixture")
    await db.execute("INSERT INTO voice_command_queue VALUES('voice')")
    await _add(db, "voice")
    await db.execute("""INSERT INTO room_tasks(task_id, refs) VALUES('ref','[{"kind":"voice_event"}]');
        INSERT INTO room_task_events(task_id) VALUES('ref');
        INSERT INTO room_tasks(task_id) VALUES('attested');
        INSERT INTO room_task_events(task_id,data) VALUES('attested','{"receipt_id":"42"}');
        INSERT INTO room_task_events(room,task_id) VALUES('elsewhere','before')""")
    tr = db.transaction()
    await tr.start()
    await _add(db, "rolled")
    await tr.rollback()
    assert not await db.fetch("SELECT * FROM office_notice")
    assert (await _manage(1))["state"] == "not_queued"


async def test_permit_hold_single_reservation_and_terminal_receipt(db):
    e = await _add(db)
    cut = datetime.now(UTC) - timedelta(seconds=30)
    with pytest.raises(ValueError):
        await _manage(e, agent="other")
    with pytest.raises(ValueError):
        await _manage(e, result=" ")
    assert (await _manage(e, "status"))["state"] == "pending"
    assert (await _manage(e))["state"] == "ready"
    with pytest.raises(ValueError):
        await _manage(e, result="changed")
    await _manage(e, "hold")
    assert await n.claim_notice(cut) is None
    await _manage(e)
    await db.execute("UPDATE office_notice SET permit_until=now()-interval '1 minute'")
    assert await n.claim_notice(cut) is None
    await _manage(e)
    assert await n.claim_notice(datetime.now(UTC) + timedelta(minutes=1)) is None
    found = await asyncio.gather(n.claim_notice(cut), n.claim_notice(cut))
    assert sum(x is not None for x in found) == 1
    await n.settle_notice(e, "sent", 321)
    assert await _manage(e) == {"state": "sent", "message_id": 321}
    await db.execute("INSERT INTO room_task_events(task_id) VALUES('sample')")
    assert await db.fetchval("SELECT count(*) FROM office_notice") == 1
    assert await n.claim_notice(cut) is None


@pytest.mark.parametrize(("response","expected"), [(234,"sent"),(False,"unknown"),(None,"unknown"),
                                                     (TimeoutError(),"unknown"),
                                                     (ConnectionRefusedError(),"rejected")])
async def test_worker_receipt_and_failures(db,response,expected):
    e = await _add(db)
    await _manage(e)
    send = AsyncMock(side_effect=response if isinstance(response, Exception) else None,
                     return_value=response)
    cut = datetime.now(UTC) - timedelta(seconds=30)
    assert await w.send_next_notice(send,cut)
    assert (await _manage(e,"status"))["state"] == expected
    assert not await w.send_next_notice(send,cut)
    assert send.await_count == 1


async def test_cutover_bounds(db,monkeypatch):
    monkeypatch.delenv("OFFICE_NOTICE_CUTOVER_UTC", raising=False)
    assert w.notice_cutover() is None
    monkeypatch.setenv("OFFICE_NOTICE_CUTOVER_UTC", "2025-05-05T00:00:00")
    with pytest.raises(ValueError):
        w.notice_cutover()
    monkeypatch.setenv("OFFICE_NOTICE_CUTOVER_UTC", "2025-05-05T00:00:00Z")
    assert w.notice_cutover().tzinfo is not None
    with pytest.raises(ValueError):
        await n.claim_notice(datetime(2025, 5, 5))
    with pytest.raises(ValueError):
        await n.settle_notice(1,"sent",False)


async def test_definite_rejection_limit_and_missing_schema(db):
    e = await _add(db)
    cut = datetime.now(UTC) - timedelta(seconds=10)
    for _ in range(3):
        await _manage(e)
        assert await n.claim_notice(cut)
        await n.settle_notice(e, "rejected")
    with pytest.raises(ValueError, match="limit"):
        await _manage(e)
    await db.execute("DROP TABLE office_notice")
    assert (await _manage(e))["state"] == "migration_required"


async def test_event_first_flush_and_late_voice_metadata(db):
    await db.execute("INSERT INTO room_tasks(task_id,status) VALUES('sample','in_progress')")
    async with db.transaction():
        e = await db.fetchval("INSERT INTO room_task_events(task_id) VALUES('sample') RETURNING id")
        await db.execute("UPDATE room_tasks SET status='done' WHERE task_id='sample'")
    assert (await _manage(e))["state"] == "ready"
    await db.execute("UPDATE room_tasks SET refs=$1::jsonb WHERE task_id='sample'",
                     '[{"kind":"voice_command"}]')
    assert await n.claim_notice(datetime.now(UTC) - timedelta(seconds=10)) is None
