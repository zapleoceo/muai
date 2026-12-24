from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from office_pm_helpers import listening
from sqlalchemy import select
from test_inbox_delivery_recovery import event, task
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.messages import post_message
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ROOM = "main"
KEY = "test-dedupe-blocked"
SESSIONS = ("SelectedSession", "OtherSession")


async def routeable_reviewers(sqlite_db, at, registrations):
    async with sqlite_db() as db:
        for name, instance_id in registrations.items():
            registration = await db.get(RoomLeaseInstanceRow, instance_id)
            registration.last_seen_at = at - timedelta(seconds=2)
            listening(registration, at - timedelta(seconds=1))
            ping = here(name)
            ping.message_id = f"presence-{name}-{at.isoformat()}"
            ping.created_at = at - timedelta(seconds=1)
            db.add(ping)


async def requests(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(RoomMessageRow).where(
            RoomMessageRow.room == ROOM, RoomMessageRow.task_id == KEY,
            RoomMessageRow.from_agent == "watchdog", RoomMessageRow.status == "request",
        ).order_by(RoomMessageRow.id)))


@pytest.mark.parametrize(
    "sender", ["selected", "resumed", "no_session", "other_session", "other_instance", "legacy", "no_reply"],
)
async def test_blocked_reply_only_suppresses_its_own_wait(sqlite_db, monkeypatch, sender):
    monkeypatch.setattr(pm, "_rounds", {})
    registrations, handles = {}, {}
    for name in SESSIONS:
        registration = await register_instance(
            principal="dot", label=f"Display {name}", session=name,
            client_info={"executor_model": "gpt-6.2-sol"})
        registrations[name] = registration["instance_id"]
        handles[name] = registration["instance"]

    now = utc_naive_now()
    old_wait = now - timedelta(hours=1)
    row = task(KEY, status="blocked", waiting_until=old_wait, waiting_reason="synthetic blocker",
               next_checkpoint_at=now - timedelta(minutes=1))
    row.project, row.auto_pickup = "Vera", False
    await add(sqlite_db, row, Grant(room=ROOM, project="vera", principals=["dot"],
                                  version=1, changed_by="owner", reason="synthetic fixture"))
    await routeable_reviewers(sqlite_db, now, registrations)
    assert await pm.reconcile_office(now) == [KEY]
    first, = await requests(sqlite_db)
    async with sqlite_db() as db:
        checkpoint = await db.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.room == ROOM, RoomTaskEventRow.task_id == KEY,
            RoomTaskEventRow.kind == "watchdog_action").order_by(RoomTaskEventRow.id.desc()).limit(1))
        selected = checkpoint.data["reviewer"]
        assert checkpoint.data["checked_wait"] == old_wait.isoformat()
    assert first.to_agent == "dot"
    assert selected in SESSIONS
    other = next(name for name in SESSIONS if name != selected)
    claimed_session = {"no_session": None, "other_session": other}.get(sender, selected)
    valid = sender in {"selected", "resumed", "no_session"}
    handle = None if sender == "legacy" else handles[selected if valid else other]
    if sender == "resumed":
        resumed = await register_instance(principal="dot", session=selected, resume=handle)
        handle = resumed["instance"]
    if sender != "no_reply":
        await post_message(room=ROOM, task_id=KEY, message_id="synthetic-review-reply",
                           from_agent=first.to_agent, from_session=claimed_session, instance=handle,
                           in_reply_to=first.message_id, body="Synthetic technical blocker remains", status="blocked")

    same_wait_tick = now + timedelta(minutes=16)
    await routeable_reviewers(sqlite_db, same_wait_tick, registrations)
    monkeypatch.setattr(pm, "_rounds", {})
    await pm.reconcile_office(same_wait_tick)
    after_reply = await requests(sqlite_db)
    expected_same_wait_count = 1 if valid else 2
    assert len(after_reply) == expected_same_wait_count
    assert after_reply[0].message_id == first.message_id
    assert len({m.message_id for m in after_reply}) == len(after_reply)

    new_wait = now + timedelta(minutes=35)
    async with sqlite_db() as db:
        existing = await db.get(RoomTaskRow, (ROOM, KEY))
        existing.waiting_until = new_wait
        existing.next_checkpoint_at = new_wait
        db.add(event(KEY, "waiting", at=now + timedelta(minutes=20)))
    await pm.reconcile_office(new_wait - timedelta(seconds=1))
    assert len(await requests(sqlite_db)) == expected_same_wait_count

    await routeable_reviewers(sqlite_db, new_wait + timedelta(seconds=1), registrations)
    await pm.reconcile_office(new_wait + timedelta(seconds=1))
    all_requests = await requests(sqlite_db)
    assert len(all_requests) == expected_same_wait_count + 1
    assert len({m.message_id for m in all_requests}) == len(all_requests)
    async with sqlite_db() as db:
        final = await db.get(RoomTaskRow, (ROOM, KEY))
        assert final.status == "blocked" and not final.lease_holder and not final.auto_pickup
        assert final.responsible == "Acer_Inbox" and final.waiting_until == new_wait
