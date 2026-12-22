"""Exercise out-of-order BIGSERIAL commits with three independent connections."""
from __future__ import annotations

import os
from uuid import uuid4

import pytest
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room.task_changes import page


@pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"), reason="requires test Postgres")
@pytest.mark.asyncio
async def test_later_id_commits_first() -> None:
    url = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
    room = f"feed-{uuid4().hex}"
    await close_engine()
    engine = await init_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(RoomTaskEventRow.__table__.create, checkfirst=True)
        async with get_session() as first:
            first.add(RoomTaskEventRow(room=room, task_id="first", kind="blocked"))
            await first.flush()
            async with get_session() as second:
                second.add(RoomTaskEventRow(room=room, task_id="second", kind="progress"))
            waiting = await page(room=room, after_id=0, limit=2)
            assert waiting["retry"] and waiting["next_after_id"] == 0
        ready = await page(room=room, after_id=0, limit=2)
        assert not ready["retry"]
        assert [e["task_id"] for e in ready["changes"]] == ["first", "second"]
    finally:
        await close_engine()
