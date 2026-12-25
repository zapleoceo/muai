"""Two bots, one question on Postgres: the bot whose query began before the other one committed sends nothing."""
from __future__ import annotations

import asyncio
import os
from contextvars import ContextVar
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

# The bot reads them on import. The same values as in tests/unit/conftest.py.
for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)

from bot_telegram import office_questions as bot
from sqlalchemy import String, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import questions, tasks

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_awake"), pytest.mark.skipif(not URL, reason="requires local PostgreSQL test database")]
GATE = 25122026
SLOW: ContextVar[bool] = ContextVar("slow_bot", default=False)  # one value per task, as in two processes


@pytest_asyncio.fixture
async def pg(monkeypatch, pg_schema_reset):
    await close_engine()
    engine = await init_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    monkeypatch.setenv("PM_ENGINE", "off")
    yield
    await close_engine()


async def _until_waiting() -> None:
    """The query of the slow bot has its snapshot and stands at the gate."""
    async with asyncio.timeout(20):
        while True:
            async with get_session() as db:
                if await db.scalar(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                                        "AND objid = :gate"), {"gate": GATE}):
                    return
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("state", ["new", "refused", "reminder"])
async def test_a_bot_with_an_old_snapshot_sends_nothing(pg, monkeypatch, state):
    monkeypatch.setattr(bot, "awake", lambda now: state == "reminder")
    lease = await tasks.claim(room="main", task_id="t", agent="claude", title="Отчёт", lease_seconds=600)
    asked = await questions.ask(room="main", task_id="t", agent="claude", fencing_token=lease["fencing_token"],
                                question="Оплатить счёт за хостинг?")
    receipt = (bot.KIND, str(asked["qid"]))
    if state != "new":
        assert await bot.send_next(AsyncMock(side_effect=[ConnectionRefusedError() if state == "refused" else 4]), 7, 8)
        async with get_session() as db:
            claim = await db.get(bot.Item, receipt)
            claim.body = {**claim.body, **({"retry_at": "2000-01-01"} if state == "refused" else {})}
            (await db.get(RoomTaskRow, ("main", "t"))).project = "muai"
            question = await db.get(bot.Question, asked["qid"])
            question.asked_at = question.asked_at - bot.REMIND_AFTER - timedelta(minutes=1)
    query_width = 4 if state == "reminder" else 5  # the columns of the query to stop: a reminder, a claim
    execute = AsyncSession.execute

    async def gated(self, statement, *args, **kwargs):
        if SLOW.get() and len(getattr(statement, "column_descriptions", [])) == query_width:
            # Postgres computes the condition after the snapshot and before the lock of the question.
            statement = statement.where(cast(func.pg_advisory_xact_lock_shared(GATE), String).is_not(None))
        return await execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", gated)
    first, second = AsyncMock(return_value=5), AsyncMock(return_value=6)

    async def slow_bot() -> bool:
        SLOW.set(True)
        return await bot.send_next(second, 7, 8)

    async with get_session() as holder:
        await holder.execute(select(func.pg_advisory_xact_lock(GATE)))
        slow = asyncio.create_task(slow_bot())
        await _until_waiting()
        assert await bot.send_next(first, 7, 8)
    assert not await slow
    assert first.await_count == 1 and not second.await_count
    assert not await bot.send_next(second, 7, 8)
    async with get_session() as db:
        assert (await db.get(bot.Item, receipt)).body["message_id"] == 5
