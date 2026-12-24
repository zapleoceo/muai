"""The journal revision on real Postgres: JSON filters and an id committed out of order."""
from __future__ import annotations

import os

import pytest
from dashboard.console.department.listener_repo import office_revision
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskEventRow


@pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"), reason="requires test Postgres")
@pytest.mark.asyncio
async def test_revision_sees_facts_and_late_commits() -> None:
    url = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

    def event(kind: str, data: dict | None = None) -> RoomTaskEventRow:
        return RoomTaskEventRow(room="revision", task_id="T", kind=kind, data=data)

    async def revision() -> str:
        async with get_session() as s:
            return await office_revision(s)

    async def write(kind: str, data: dict | None = None) -> str:
        async with get_session() as s:
            s.add(event(kind, data))
        return await revision()
    await close_engine()
    engine = await init_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(RoomTaskEventRow.__table__.create, checkfirst=True)
        start = await revision()
        assert await write("heartbeat") == await write("watchdog_action", {"action": "remind"}) == start
        edited = await write("heartbeat", {"metadata_changed": True})
        snoozed = await write("watchdog_action", {"action": "owner_snooze"})
        assert len({start, edited, snoozed}) == 3
        async with get_session() as slow:
            slow.add(event("blocked"))
            await slow.flush()
            passed = await write("done")
        assert await revision() != passed
    finally:
        await close_engine()
