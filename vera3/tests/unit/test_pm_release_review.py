"""An offline coordinator can delegate a fact check, never the task or acceptance."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_release_review
from dashboard import pm_supervision as pm
from office_pm_helpers import listening, pm_test_route
from sqlalchemy import select
from test_office_block_review_reply import routeable_reviewers
from test_post_release_verification import _card
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room import block_review_reply, messages
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_attention import attention_map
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
                                     "dependency", "wait", "old", "not_independent",
                                     "missing_expiry", "live_progress", "handoff"])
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
        elif change in {"missing_expiry", "live_progress", "handoff"}:
            row.lease_holder = "dot"
            row.status = "in_progress" if change == "live_progress" else "open"
            if change == "live_progress":
                row.lease_until = now + MIN
            if change == "handoff":
                row.lease_until, row.pending_handoff_to = now - MIN, "other"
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


@pytest.mark.parametrize("broken_link", [False, True])
async def test_direct_room_order_after_batched_release_keeps_exact_qa(sqlite_db, monkeypatch, broken_link):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setattr(pm.pm_waiting, "_quiet", {})
    rev, _ = await _card(sqlite_db, next_action="Confirm actual server checks")
    now = utc_naive_now() + 20*MIN
    async with sqlite_db() as db:
        await db.delete(await db.get(Item, ("office_pm", "t1")))
        row = await db.get(Task, KEY)
        row.created_by, row.fencing_token = "dot", 4
        row.last_progress_at = now - 30*MIN
        if broken_link:
            row.refs = [{"kind": "source", "ref": "office_pm:t1"}]
        event = await db.get(Event, rev)
        event.data = {k: v for k, v in event.data.items() if k != "ci_attempt"}
        snapshot = await db.get(Snapshot, ("muai", 123))
        snapshot.facts = {**snapshot.facts, "landed_tree": "e"*40}
    await _listener(sqlite_db, monkeypatch, now, active=False)
    assert await pm.reconcile_office(now) == ["t1"]
    later = now + 16*MIN
    await _listener(sqlite_db, monkeypatch, later)
    assert await pm.reconcile_office(later) == ([] if broken_link else ["t1"])
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        label = (await attention_map(db, [row], later, for_display=True))[KEY]
        assert label.board_action["role"] == ("PM" if broken_link else "Проверка фактов")
        assert row.status == "open" and row.fencing_token == 4 and await under_review(db, row)
        assert "ci_attempt" not in (await db.get(Event, rev)).data
        assert row.next_action == "Confirm actual server checks"
    await _listener(sqlite_db, monkeypatch, later + 17*MIN)
    assert not await pm.reconcile_office(later + 17*MIN)
    async with sqlite_db() as db:
        requests = list(await db.scalars(select(Message).where(Message.status == "request")))
        assert len(requests) == (0 if broken_link else 1)


@pytest.mark.parametrize("expired", [False, True])
async def test_reply_ends_only_the_matching_check(sqlite_db, monkeypatch, expired):
    monkeypatch.setattr(pm.pm_waiting, "_quiet", {})
    rev, _ = await _card(sqlite_db)
    now = utc_naive_now() + 20*MIN
    who = await register_instance(principal="dot", label="Verify", session="Verify",
                                  client_info={"executor_model": "gpt-6.2-astra"})
    async with sqlite_db() as db:
        db.add(Grant(room="main", project="muai", principals=["dot"], version=1, changed_by="owner",
                     reason="synthetic project access"))
        row = await db.get(Task, KEY)
        row.created_by, row.fencing_token = "dot", 3
        if expired:
            row.status, row.lease_holder = "in_progress", "developer"
            row.lease_until = utc_naive_now() - MIN
        await db.delete(await db.get(Item, ("office_pm", "t1")))
    await routeable_reviewers(sqlite_db, now, {"Verify": who["instance_id"]})
    routes = AsyncMock(wraps=pm.selection.pm_routes)
    monkeypatch.setattr(pm.selection, "pm_routes", routes)
    assert await pm.reconcile_office(now) == ["t1"]
    async with sqlite_db() as db:
        msg = (await db.scalars(select(Message).where(Message.task_id == "t1"))).one()
        assert msg.status == "request"
    args = {"room": "main", "task_id": "t1", "from_agent": "dot", "instance": who["instance"],
            "body": "Checked the release", "in_reply_to": msg.message_id, "status": "info"}
    await messages.post_message(**args, message_id="wrong", from_session="other")
    answer, _ = await messages.post_message(**args, message_id="right", from_session="Verify")
    await messages.post_message(**args, message_id="repeat", from_session="Verify")
    async with sqlite_db() as db:
        receipt = (await db.scalars(select(Event).where(
            Event.data["action"].as_string() == block_review_reply.RELEASE_REPLY))).one()
        assert receipt.data["reply_id"] == answer["id"] and receipt.data["qa_revision"] == rev
        row = await db.get(Task, KEY)
        assert await under_review(db, row) and row.fencing_token == 3
        assert row.status == ("in_progress" if expired else "open")
        assert row.lease_holder == ("developer" if expired else None)
    routes.reset_mock()
    await pm.reconcile_office(now + 16*MIN)
    routes.assert_not_called()
