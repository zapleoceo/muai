# ruff: noqa: E402, F403
"""The replaced answer on PostgreSQL: who reads it, and a card that is closed at the same moment."""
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

from test_new_answer_read import *
from test_new_answer_read import NEW, OLD, _answer, _by_agent, _card
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskRow

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not URL, reason="requires local PostgreSQL test database")]


@pytest_asyncio.fixture
async def sqlite_db(monkeypatch, pg_schema_reset):
    """The tests take the database by this name. Here it is PostgreSQL."""
    await close_engine()
    engine = await init_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    monkeypatch.setenv("PM_ENGINE", "off")
    yield get_session
    await close_engine()


async def test_a_card_closed_at_the_same_moment_gets_the_check(sqlite_db):
    """The executor finishes while the owner answers: the answer waits for the card and sees it closed."""
    ident, key = await _by_agent(None, OLD, pm_preparing=False)
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id=key, title="Выгрузка", created_by="office_dashboard", status="in_progress",
                           project="Vera", personal=False, fencing_token=1))
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", key), with_for_update=True)
        card.status = "done"
        await db.flush()
        answer = asyncio.create_task(_answer(ident, NEW))
        await asyncio.sleep(1)
        waited = not answer.done()
    assert await asyncio.wait_for(answer, 20) and waited
    follow = await _card(f"inbox-answer-{ident}")
    assert follow is not None and "закрыта" in follow.next_action and (await _card(key)).status == "done"
