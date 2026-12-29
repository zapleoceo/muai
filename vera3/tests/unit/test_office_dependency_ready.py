"""A dependency can make its own blocked parents available without a PM round."""
from datetime import timedelta

import pytest
from dashboard.dependency_ready import recheck_parents
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.offers_repo import first_offer_start, offer_candidates
from vera_shared.room import tasks
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.timeutil import utc_naive_now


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


@pytest.mark.asyncio
async def test_old_open_parent_enters_its_first_offer_window_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "muai")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    monkeypatch.setenv("PM_ENGINE", "off")
    room = "main"
    old = utc_naive_now() - timedelta(hours=2)
    await tasks.claim(room=room, task_id="dependency", agent="claude", lease_seconds=600)
    async with get_session() as db:
        for key, deps in (("old-parent", ["dependency"]), ("another-dependency", ["dependency", "not-done"])):
            db.add(RoomTaskRow(room=room, task_id=key, title=key, created_by="claude",
                               project="muai", status="open", auto_pickup=True, depends_on=deps, created_at=old))

    assert await recheck_parents(room, "dependency") == []
    await tasks.release(room=room, task_id="dependency", agent="claude", fencing_token=1, status="done")
    assert await recheck_parents(room, "dependency") == ["old-parent"]
    assert await recheck_parents(room, "dependency") == []

    now = utc_naive_now()
    recent = now - timedelta(seconds=30)
    async with get_session() as db:
        parent = await db.get(RoomTaskRow, (room, "old-parent"))
        assert parent.status == "open" and parent.lease_holder is None
        assert recent <= await first_offer_start(db, parent, now) <= now
        assert await offer_candidates(db, room, since=recent, now=now,
                                      projects=frozenset({"muai"}), limit=10) == ["old-parent"]
