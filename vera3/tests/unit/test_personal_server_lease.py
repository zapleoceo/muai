"""Personal metadata does not restrict leases; server project grants still do."""
from __future__ import annotations

import pytest
from test_inbox_dispatch import add
from test_open_pool import _grant, _join
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import task_queue, tasks
from vera_shared.room.task_errors import TaskBusy

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("via", ["claim", "next"])
@pytest.mark.parametrize("personal", [True, False])
async def test_server_can_take_and_complete_a_marked_card(sqlite_db, via, personal):
    joined = await _join(sqlite_db, "broker-codex", "Server")
    await add(sqlite_db, _grant("muai", "broker-codex"), RoomTaskRow(
        room="main", task_id="marked", created_by="office_dashboard", project="muai",
        title="Synthetic lease check", personal=personal, responsible="Server", auto_pickup=True))
    args = {"room": "main", "agent": "broker-codex", "session": "Server",
            "instance": joined["instance"], "lease_seconds": 120}
    held = (await tasks.claim(**args, task_id="marked") if via == "claim" else
            await task_queue.next_task(**args, project="muai", account=None))
    assert held["task_id"] == "marked" and held["personal"] is personal
    closed = await tasks.release(room="main", task_id="marked", agent="broker-codex",
                                 instance=joined["instance"], fencing_token=held["fencing_token"],
                                 status="done", owner_result="Synthetic lease check completed")
    assert closed["status"] == "done"


@pytest.mark.parametrize("personal", [True, False])
async def test_personal_mark_does_not_replace_a_server_project_grant(sqlite_db, personal):
    joined = await _join(sqlite_db, "broker-codex", "Server")
    await add(sqlite_db, _grant("muai", "broker-codex"), RoomTaskRow(
        room="main", task_id="other-project", created_by="office_dashboard", project="veranda",
        personal=personal, auto_pickup=True))
    args = {"room": "main", "agent": "broker-codex", "session": "Server",
            "instance": joined["instance"], "lease_seconds": 120}
    assert await task_queue.next_task(**args, project="veranda", account=None) is None
    with pytest.raises(TaskBusy, match="project_access_required"):
        await tasks.claim(**args, task_id="other-project")
