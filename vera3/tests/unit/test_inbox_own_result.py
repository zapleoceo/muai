"""An input that needs no executor ends in the receipt with its result and never reaches the Office."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_continuity import setup_inbox
from test_inbox_dispatch import add, event
from test_inbox_recovery import lease
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.runtime_rapid import rapid

pytestmark = pytest.mark.asyncio


async def test_own_result_closes_the_input_without_a_card(sqlite_db):
    at = await setup_inbox()
    await add(sqlite_db, event(1, received_at=at))
    agent = AsyncMock(return_value={"route": "memory", "outcome": "Встреча перенесена на среду"})
    receipt = await rapid.process_event(await lease(1), agent=agent)
    stored = await st.require(repo.RECEIPT, "1")
    assert receipt is None and stored["decision"] == "memory" and not stored["task_id"]
    assert stored["reason"] == "Агент: Встреча перенесена на среду" and not stored.get("review")
    assert (await st.require(jobs.INPUT, "1"))["state"] == "decided"
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomTaskRow)))
        assert not list(await db.scalars(select(RoomMessageRow)))
