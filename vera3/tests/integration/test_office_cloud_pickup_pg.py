"""Настоящий Postgres: два процесса mcp дают ровно один облачный запуск."""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (os.environ.get("RUN_INTEGRATION_TESTS") or os.environ.get("TEST_DATABASE_URL")),
        reason="Postgres required: set TEST_DATABASE_URL or RUN_INTEGRATION_TESTS=1"),
]
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    from vera_shared.db.engine import close_engine, get_session, init_engine

    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_parallel_reservations_then_restart(pg_db):
    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.office.cloud_pickup_repo import (
        KIND,
        candidates,
        launch_waiting,
        reserve,
    )
    from vera_shared.office.pm_owner_choice import CHOOSING

    cards = ("cloud-race", "cloud-second")
    async with pg_db() as s:
        for task_id in cards:
            s.add(Task(room="main", task_id=task_id, project="muai", title="Fix queue",
                       created_by="office_dashboard", responsible="PM", auto_pickup=True))
            s.add(Item(kind="office_pm", id=task_id, body={
                "project": "muai", "access_required": [], "stage": CHOOSING,
                "work_estimate": {"hours": 1, "reason": "implementation and tests"},
            }))
    # один процесс берёт две разные карточки, другой ту же: запуск всё равно один
    won = await asyncio.gather(*(reserve("main", task_id, ["Claude"]) for task_id in (*cards, cards[0])))
    assert sorted(won, key=str) == ["Claude", None, None]
    assert await launch_waiting("main")
    assert len(await candidates("main")) == 1
    first = cards[0] if won[0] or won[2] else cards[1]
    async with pg_db() as s:
        assert (await s.get(Item, (KIND, first))).body["state"] == "reserved"
        card = await s.get(Task, ("main", first))
        assert card.status == "open" and card.lease_holder is None
