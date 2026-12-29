"""A dependency can make its own blocked parents available without a PM round."""
import pytest
from dashboard.dependency_ready import recheck_parents
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.owner_task_actions import snooze_by_owner


@pytest.mark.asyncio
async def test_committed_done_rechecks_only_eligible_dependency_parents(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    room, agent = "main", "claude"

    async def finish(key, status, note=None):
        await tasks.claim(room=room, task_id=key, agent=agent, lease_seconds=600)
        await tasks.release(room=room, task_id=key, agent=agent, fencing_token=1, status=status, note=note)

    await finish("earlier", "done")
    for key, child in (("ready", "last"), ("paused", "last"), ("submitted", "last"), ("unrelated", "earlier")):
        await finish(key, "blocked", note=f"depends_on={child}")
        async with get_session() as db:
            row = await db.get(RoomTaskRow, (room, key))
            row.project, row.auto_pickup = "muai", True
            row.depends_on = ["earlier", "last"] if key == "ready" else [child]
            if key == "submitted":
                row.refs = [{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/123"}]
    await snooze_by_owner(room=room, task_id="paused", reason="По решению владельца")

    assert await recheck_parents(room, "last") == []
    await finish("last", "done")
    assert await recheck_parents(room, "last") == ["ready"]
    assert await recheck_parents(room, "last") == []
    async with get_session() as db:
        for key, status in (("ready", "open"), ("paused", "blocked"), ("submitted", "blocked"),
                            ("unrelated", "blocked")):
            row = await db.get(RoomTaskRow, (room, key))
            assert (row.status, row.lease_holder, row.fencing_token) == (status, None, 1)
