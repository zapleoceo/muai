"""Доставка MCP Events на живом PostgreSQL: две копии службы не отправляют одно событие дважды.

Каждая строка бронируется FOR UPDATE SKIP LOCKED прямо перед своей попыткой, попытка
засчитывается отдельным коммитом до запроса, поэтому вторая копия не видит ни запертую, ни уже
взятую строку.
"""
from __future__ import annotations

import asyncio
import base64
import os
from collections import Counter
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from vera_mcp import events_net
from vera_mcp.events_deliver import deliver_due
from vera_shared.crypto import encrypt
from vera_shared.db.engine import close_engine, get_engine, get_session, init_engine
from vera_shared.db.models_room_events import (
    RoomEventOutboxRow,
    RoomEventSubscriptionRow,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
KEY = "unit-test-room-key-not-production-0123456789"
SECRET = "whsec_" + base64.b64encode(os.urandom(32)).decode()
PRINCIPALS = ("claude", "codex", "claude-duet")
PER_SUB = 4


@pytest_asyncio.fixture
async def outbox(monkeypatch, pg_schema_reset):
    """Три подписки по четыре события; приёмник отвечает не сразу, чтобы проходы перекрылись."""
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ROOM_OAUTH_KEY", KEY)
    monkeypatch.setenv("ROOM_TOKENS", "claude:room-claude-0123456789-0123456789,"
                                      "codex:room-codex-abcdefghij-abcdefghij,"
                                      "claude-duet:room-duet-0123456789-0123456789-0")
    monkeypatch.delenv("ROOM_NAMES", raising=False)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    got: list[str] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        got.append(request.headers["webhook-id"])
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    async def resolve(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(events_net.net, "resolver", resolve)
    monkeypatch.setattr(events_net.net, "transport", httpx.MockTransport(receive))
    async with get_session() as s:
        for p in PRINCIPALS:
            s.add(RoomEventSubscriptionRow(
                id=f"sub_{p}", principal=p, room="main", event_name="ready", kinds=[],
                callback_url=f"https://hooks.example.test/{p}",
                encrypted_secret=encrypt(SECRET, secret=KEY),
                expires_at=utc_naive_now() + timedelta(hours=1)))
        await s.flush()
        for p in PRINCIPALS:
            for n in range(PER_SUB):
                s.add(RoomEventOutboxRow(
                    subscription_id=f"sub_{p}", event_id=f"{p}-{n}", event_name="ready",
                    task_id=f"T{n}", body='{"name":"ready"}', source_event_id=n + 1,
                    next_attempt_at=utc_naive_now() - timedelta(seconds=1)))
    yield got
    await close_engine()


async def _rows() -> list[RoomEventOutboxRow]:
    async with get_session() as s:
        return list((await s.execute(select(RoomEventOutboxRow).order_by(RoomEventOutboxRow.id))).scalars())


async def test_two_copies_never_send_one_event_twice(outbox):
    passes = await asyncio.gather(deliver_due(), deliver_due())
    assert sum(passes) == len(PRINCIPALS) * PER_SUB
    assert Counter(outbox) == Counter({f"{p}-{n}": 1 for p in PRINCIPALS for n in range(PER_SUB)})
    assert {(r.status, r.attempts) for r in await _rows()} == {("delivered", 1)}


async def test_one_copy_keeps_the_order_of_a_subscriber(outbox):
    assert await deliver_due() == len(PRINCIPALS) * PER_SUB
    for p in PRINCIPALS:
        # Точный подписчик: начало «claude-» есть и у «claude-duet-0».
        assert [e for e in outbox if e.rpartition("-")[0] == p] == [f"{p}-{n}" for n in range(PER_SUB)]


async def test_row_locked_by_another_copy_is_skipped(outbox):
    """Пока другая копия держит замок, строка не отправляется и попытка не засчитывается."""
    async with get_engine().connect() as other:
        await other.begin()
        await other.execute(text(
            "SELECT id FROM room_event_outbox WHERE event_id = 'claude-0' FOR UPDATE"))
        assert await deliver_due() == len(PRINCIPALS) * PER_SUB - 1
        await other.rollback()
    assert "claude-0" not in outbox and len(outbox) == len(set(outbox))
    locked = next(r for r in await _rows() if r.event_id == "claude-0")
    assert (locked.status, locked.attempts) == ("pending", 0)
    assert await deliver_due() == 1
    assert outbox.count("claude-0") == 1
