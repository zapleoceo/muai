"""A completed broker run without a branch is closed by the PM decision."""
from __future__ import annotations

import pytest
from dashboard.console import pm_blocks
from sqlalchemy import select
from test_office_broker_executor import env  # noqa: F401
from test_office_broker_publication import _completed, _task, opened  # noqa: F401
from test_pm_blocks import _event, _reply, _sent
from test_pm_improvements import events  # noqa: F401
from test_pm_server_role import _finish, _run
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

pytestmark = pytest.mark.asyncio


async def test_no_changes_and_finished_decision_close_the_card(sqlite_db, env, opened, events):  # noqa: F811
    executor, broker = await _completed(sqlite_db, branch=None, head_sha=None)
    await executor.pump()
    stopped = await _task(sqlite_db)
    assert stopped.status == "blocked" and "изменений в репозитории нет" in stopped.note
    assert not stopped.lease_holder and opened == [] and len(broker.submitted) == 1
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t1"))
        row.project = "muai"
    event = await _event(events, "t1")
    assert stopped.note in _sent(await pm_blocks.prepare(event))["reason"]
    result = "Проверка документа завершена, порядок работы подтверждён."
    await _finish(await _run(event, _reply("finished", text=result)))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t1"))
        done, = await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "done"))
        assert row.status == "done" and not row.lease_holder
        assert row.note == stopped.note and done.text == stopped.note
        assert done.data["owner_result"] == result
