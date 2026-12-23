"""A concurrent Room publication must wait for the confirmed cancellation transaction."""
from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.db.models_room_events import (
    RoomEventOutboxRow,
    RoomEventSubscriptionRow,
)
from vera_shared.room.messages import add_message


@pytest.mark.asyncio
async def test_publish_waits_until_confirmed_batch_commits(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL", "").startswith("postgresql+asyncpg://"):
        pytest.skip("requires local PostgreSQL")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    monkeypatch.setenv("TOKEN_SECRET", "test")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "1")
    from dashboard.console import pending_cancel as service

    schema = "cancel_test_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"],
                                 connect_args={"server_settings": {"search_path": schema, "statement_timeout": "8000"}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(service, "get_session", sessions.begin)
    started = asyncio.Event()
    finish = asyncio.Event()
    original = service.cancel_locked_by_owner

    async def pause_before_commit(*args, **kwargs):
        await original(*args, **kwargs)
        started.set()
        await asyncio.wait_for(finish.wait(), 5)

    monkeypatch.setattr(service, "cancel_locked_by_owner", pause_before_commit)

    async def publish(session, revision, items):
        body = {"pending_owner_cancellations": items, "excluded_jira_backlog": [], "current_handoffs": []}
        await add_message(session, room="main", message_id=revision, from_agent="dot",
                          to_agent="office-dashboard", body=service.SCOPE_PREFIX + json.dumps(body))

    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            for cls in (RoomMessageRow, RoomTaskRow, RoomTaskEventRow, RoomTaskQuestionRow,
                        RoomEventSubscriptionRow, RoomEventOutboxRow):
                await conn.run_sync(cls.__table__.create)
        async with sessions.begin() as s:
            s.add(RoomTaskRow(room="main", task_id="sample", created_by="test"))
            await publish(s, "one", [{"room": "main", "task_id": "sample", "source": "room:7"}])
        item = (await service.pending_view()).items[0]
        async with sessions.begin() as writer:
            pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            batch = asyncio.create_task(service.apply_pending("one", {"sample": item.updated_at}))
            await asyncio.wait_for(started.wait(), 5)
            concurrent = asyncio.create_task(publish(writer, "two", []))
            try:
                async with sessions.begin() as observer:
                    for _ in range(100):
                        if await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
                            break
                        await asyncio.sleep(0.01)
                    else:
                        pytest.fail("scope publication crossed the confirmation window")
                    assert (await observer.get(RoomTaskRow, ("main", "sample"))).status == "open"
            finally:
                finish.set()
                result, _ = await asyncio.gather(batch, concurrent)
            assert result.cancelled == 1
        assert (await service.pending_view()).scope_id == "two"
        async with sessions.begin() as s:
            assert (await s.get(RoomTaskRow, ("main", "sample"))).status == "cancelled"
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
