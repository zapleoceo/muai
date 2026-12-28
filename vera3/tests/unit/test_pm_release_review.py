"""An offline coordinator can delegate a fact check, never the task or acceptance."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_release_review
from dashboard import pm_supervision as pm
from office_pm_helpers import listening, pm_test_route
from sqlalchemy import select
from test_post_release_verification import _card
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.room.review_guard import under_review
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = "main", "t1"
MIN = timedelta(minutes=1)


async def _listener(sqlite_db, monkeypatch, now, active=True):
    async with sqlite_db() as db:
        route = await pm_test_route(db, "Independent")
        if active:
            listening(await db.get(Instance, route.instance_id), now)
    monkeypatch.setattr(pm.selection, "pm_routes", AsyncMock(return_value={"Independent": route}))


async def test_offline_coordinator_backup_preserves_release_and_goal(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setattr(pm.pm_waiting, "_quiet", {})
    rev, _ = await _card(sqlite_db, next_action="Verify deployed result")
    now = utc_naive_now() + 20*MIN
    await _listener(sqlite_db, monkeypatch, now)
    assert await pm.reconcile_office(now) == ["t1"]
    assert not await pm.reconcile_office(now + MIN)
    async with sqlite_db() as db:
        event = (await db.scalars(select(Event).where(Event.kind == "watchdog_action"))).one()
        assert event.data["release_review"] and event.data["qa_revision"] == rev
        assert event.data["reviewer"] == "Independent" and not event.data.get("block_review")
        msg = (await db.scalars(select(Message))).one()
        assert msg.status == "request" and msg.body.startswith("Independent,")
        assert "muai #123" in msg.body and "вернули" in msg.body
        row = await db.get(Task, KEY)
        assert row.status == "open" and not row.lease_holder and row.responsible == "PM"
        assert row.next_checkpoint_at == now + 15*MIN and not row.last_progress_at
        assert row.next_action == "Verify deployed result" and await under_review(db, row)


@pytest.mark.parametrize("change", ["not_listening", "owner", "hold", "pin", "lease", "other_project",
                                     "dependency", "wait", "old", "not_independent"])
async def test_reserve_does_not_override_holds_or_pick_a_stale_listener(sqlite_db, monkeypatch, change):
    await _card(sqlite_db)
    now = utc_naive_now() + 20*MIN
    await _listener(sqlite_db, monkeypatch, now, change != "not_listening")
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        prior = (await pm._signals(db, "main", ["t1"]))["t1"]
        if change == "owner":
            row.owner = "human"
        elif change == "hold":
            row.recovery_hold = True
        elif change == "pin":
            monkeypatch.setattr(pm.pm_owner_choice, "owner_assigned", AsyncMock(return_value=True))
        elif change == "lease":
            row.lease_holder, row.lease_until = "dot", now + MIN
        elif change == "other_project":
            row.project = "AIbroker"
        elif change == "dependency":
            row.depends_on = ["unresolved"]
        elif change == "wait":
            row.waiting_reason = "owner"
        elif change == "old":
            prior["stage_at"] -= MIN
        elif change == "not_independent":
            monkeypatch.setattr(pm_release_review.qa_independence, "may_review", AsyncMock(return_value="author"))
        assert await pm_release_review.backup(db, row, now, prior) is None
