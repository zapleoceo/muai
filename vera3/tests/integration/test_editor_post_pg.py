"""PostgreSQL: one post per edition under parallel requests, two loops and a restart."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import httpx
import pytest
from dashboard.console.department import editor_hub, editor_media
from dashboard.console.studio_team import state as st
from editor_kit import CAPTION, install, post, ready_cover, stored
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/084_console_studio_items.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


class Hub:
    """Keeps the contract of the Hub: a repeated request_id returns the first send."""

    def __init__(self) -> None:
        self.sends, self.lose = {}, True

    async def call(self, tool: str, **args: object) -> dict:
        await asyncio.sleep(0)
        if tool == "telegram_upload_part":
            return {"attachment_id": args["sha256"]}
        if tool == "telegram_send_status":
            return {"status": "sent", "message_id": 5}
        sent = self.sends.setdefault(args["request_id"], (args["text"], args["attachment_id"], args["chat_id"]))
        assert sent == (args["text"], args["attachment_id"], args["chat_id"])
        if self.lose:
            self.lose = False
            raise httpx.ReadTimeout("lost")
        return {"pending_id": "p1"}


async def test_parallel_requests_two_loops_and_restart(monkeypatch):
    schema = "editor_" + uuid.uuid4().hex
    admin = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engines = []

    def connect() -> None:
        """A new process: nothing is left but the database."""
        engine = create_async_engine(URL, pool_size=5, connect_args={"server_settings": {"search_path": schema}})
        engines.append(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        @asynccontextmanager
        async def session():
            async with factory.begin() as s:
                yield s
        monkeypatch.setattr(st, "get_session", session)

    install(monkeypatch)
    hub = Hub()
    monkeypatch.setattr(editor_hub, "call", hub.call)
    try:
        await admin.execute(MIGRATION.read_text(encoding="utf-8"))
        connect()
        await ready_cover()
        # Separate locks stand for separate processes, so only PostgreSQL serializes them.
        monkeypatch.setattr(st, "_local_lock", asyncio.Lock)
        texts = [CAPTION, CAPTION + "b"] * 4
        replies = await asyncio.gather(*(post(caption=t, request_id=str(i)) for i, t in enumerate(texts)),
                                       return_exceptions=True)
        assert sum(isinstance(r, HTTPException) and r.status_code == 409 for r in replies) == 4
        assert sum(isinstance(r, dict) for r in replies) == 4
        assert await admin.fetchval("SELECT count(*) FROM console_studio_items WHERE kind = 'editor_post'") == 1
        await asyncio.gather(editor_media.advance(), editor_media.advance())
        connect()
        for _ in range(4):
            await asyncio.gather(editor_media.advance(), editor_media.advance())
        assert (await stored())["receipt"]["message_id"] == 5 and len(hub.sends) == 1
    finally:
        for engine in engines:
            await engine.dispose()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()
