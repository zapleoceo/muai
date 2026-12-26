# ruff: noqa: E402
"""PostgreSQL: the owner's answer meets the delivery of the same card in a real deadlock (40P01) and is still written once.

The answer takes the rows `office_pm` and `inbox_receipt`, then the card. The delivery takes the card, then `office_pm`.
Two real transactions meet there. Barriers (events) put them in that order, no pauses: the delivery holds the card,
the answer holds the brief, the delivery waits for the brief, only then the answer asks for the card and closes the
circle. Postgres looks for a circle once per wait, after `deadlock_timeout`. The delivery has a timeout longer than the
test, so the answer is the one that finds the circle and is cancelled, however slow the machine is.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from dashboard.console.inbox import clarifications
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from test_new_answer import NEW, _brief, _by_agent
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import new_answer
from vera_shared.inbox.clarification import KIND
from vera_shared.room.task_events import record_event

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not URL, reason="requires local PostgreSQL test database")]
OLD = "Ответ агента про XLSX"
ISSUED = "выдана исполнителю"
LIMIT_S = 60


@pytest_asyncio.fixture
async def pg(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setenv("PM_ENGINE", "off")
    await close_engine()
    engine = await init_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


class Meeting:
    """The two sides of the deadlock and the order they go in."""

    def __init__(self, monkeypatch, ident: int, key: str):
        self.ident, self.key = ident, key
        self.answer_holds_brief = asyncio.Event()
        self.delivery_waits_for_brief = asyncio.Event()
        self.delivery_pid = 0
        self.answer_tries = 0
        real = new_answer.lock

        async def lock(db, event_id):
            found = await real(db, event_id)  # the answer holds the receipt and the brief now
            self.answer_tries += 1
            if self.answer_tries == 1:  # only the first try waits: the repeat must go through
                self.answer_holds_brief.set()
                await self.delivery_waits_for_brief.wait()
            return found

        monkeypatch.setattr(new_answer, "lock", lock)

    async def delivery(self) -> None:
        """The order of `delivery*.py`: the card first, then the brief and the receipt. It writes the issue once."""
        async with get_session() as db:
            await db.execute(text(f"SET LOCAL deadlock_timeout = '{LIMIT_S * 2}s'"))
            await db.get(RoomTaskRow, ("main", self.key), with_for_update=True)
            pid = await db.scalar(text("SELECT pg_backend_pid()"))
            await self.answer_holds_brief.wait()
            self.delivery_pid = pid  # from here on its only wait for a lock is the one for the brief
            await db.get(Item, (new_answer.BRIEF, self.key), with_for_update=True)
            await db.get(Item, (new_answer.RECEIPT, str(self.ident)), with_for_update=True)
            await record_event(db, room="main", task_id=self.key, kind="progress", agent="office_dashboard",
                               source_kind="service", text=ISSUED)

    async def watch(self) -> None:
        """The delivery is waiting for the brief when Postgres shows its lock that is not granted."""
        async with get_session() as db:
            while not await db.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid = :pid"),
                                      {"pid": self.delivery_pid}):
                await asyncio.sleep(0.01)
        self.delivery_waits_for_brief.set()


async def _world():
    ident, key = await _by_agent(None, OLD, pm_preparing=False)
    await _brief(ident, key)
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id=key, title="Выгрузка", created_by="office_dashboard",
                           status="in_progress", project="Vera", personal=False, fencing_token=1))
    return ident, key


async def _count(db, model, *where) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(*where))


async def test_the_answer_is_written_once_when_the_delivery_takes_the_card_at_the_same_moment(pg, monkeypatch):
    ident, key = await _world()
    meeting = Meeting(monkeypatch, ident, key)
    async with asyncio.timeout(LIMIT_S):
        answered, *_ = await asyncio.gather(clarifications.answer(ident, {"answer": NEW}),
                                            meeting.delivery(), meeting.watch())
    assert answered["accepted"] is True
    assert meeting.answer_tries == 2  # Postgres really cancelled the first try; without the repeat the owner gets an error
    async with get_session() as db:
        body = (await db.get(Item, (KIND, str(ident)))).body
        assert body["status"] == "answered" and body["answer"] == NEW and len(body["history"]) == 1
        assert body["history"][0]["answer"] == OLD
        assert await _count(db, RoomMessageRow, RoomMessageRow.message_id == f"inbox-q-{ident}-owner") == 1
        assert await _count(db, RoomTaskRow, RoomTaskRow.task_id == f"inbox-answer-{ident}") == 1
        assert await _count(db, RoomTaskEventRow, RoomTaskEventRow.task_id == key,
                            RoomTaskEventRow.text == ISSUED) == 1


async def test_without_the_repeat_the_same_meeting_loses_the_answer(pg, monkeypatch):
    """The control: the entrance without `run_transaction` fails in this meeting, so the test above does prove the repeat."""
    ident, key = await _world()
    meeting = Meeting(monkeypatch, ident, key)

    async def bare():
        async with get_session() as db:
            return await clarifications.answer_clarification(db, ident, NEW)

    async with asyncio.timeout(LIMIT_S):
        results = await asyncio.gather(bare(), meeting.delivery(), meeting.watch(), return_exceptions=True)
    assert isinstance(results[0], DBAPIError) and results[0].orig.sqlstate == "40P01"
    async with get_session() as db:
        assert (await db.get(Item, (KIND, str(ident)))).body["answer"] == OLD
