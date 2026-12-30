from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from office_pm_helpers import listening
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.lease_instances import register_instance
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


async def test_expired_block_returns_to_queue_without_a_reviewer(sqlite_db, monkeypatch):
    """Nobody is asked to confirm an expired block: the card goes back to the queue once."""
    monkeypatch.setattr(pm, "_rounds", {})
    registrations = {}
    for name in SESSIONS:
        registration = await register_instance(
            principal="dot", label=f"Display {name}", session=name,
            client_info={"executor_model": "gpt-6.2-sol"})
        registrations[name] = registration["instance_id"]

    now = utc_naive_now()
    row = task(KEY, status="blocked", waiting_until=now - timedelta(hours=1), waiting_reason="synthetic blocker",
               next_checkpoint_at=now - timedelta(minutes=1))
    row.project, row.auto_pickup = "Vera", False
    await add(sqlite_db, row, Grant(room=ROOM, project="muai", principals=["dot"],
                                  version=1, changed_by="owner", reason="synthetic fixture"))
    await routeable_reviewers(sqlite_db, now, registrations)
    assert await pm.reconcile_office(now) == [KEY]
    for minutes in (16, 35, 300):
        at = now + timedelta(minutes=minutes)
        await routeable_reviewers(sqlite_db, at, registrations)
        monkeypatch.setattr(pm, "_rounds", {})
        await pm.reconcile_office(at)
    assert not await requests(sqlite_db)
    async with sqlite_db() as db:
        returns = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.room == ROOM, RoomTaskEventRow.task_id == KEY,
            RoomTaskEventRow.kind == "watchdog_action")))
        assert sum(e.data.get("action") == "pm_requeue" for e in returns) == 1
        assert not any(e.data.get("block_review") for e in returns)
        final = await db.get(RoomTaskRow, (ROOM, KEY))
        assert final.status == "open" and not final.lease_holder and final.waiting_until is None


async def test_live_offer_keeps_factual_block_review_reachable(sqlite_db, monkeypatch):
    """The former hand-out path can still review a block while an offer reserves its card."""
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.room import block_review_reply
    from vera_shared.room.messages import post_message

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    now = utc_naive_now()
    registration = await register_instance(
        principal="dot", label=SESSIONS[0], session=SESSIONS[0],
        client_info={"executor_model": "gpt-6.2-sol"},
    )
    ident = registration["instance_id"]
    row = task(KEY, status="blocked", waiting_until=now - timedelta(hours=1),
               waiting_reason="Проверить помеху", next_checkpoint_at=now - timedelta(minutes=1))
    row.project, row.auto_pickup, row.personal = "Vera", True, False
    await add(sqlite_db, row, Grant(room=ROOM, project="muai", principals=["dot"],
                                  version=1, changed_by="owner", reason="synthetic fixture"))
    async with sqlite_db() as db:
        db.add(OfficeExecutorRow(executor_id=ident, principal="dot", runtime="mcp", machine="test"))
        await db.flush()
        db.add(OfficeOfferRow(offer_id="live-reservation", room=ROOM, task_id=KEY,
                              executor_id=ident, round=1, offer_epoch=1, state="sent",
                              expires_at=now + timedelta(minutes=5)))
    await routeable_reviewers(sqlite_db, now, {SESSIONS[0]: ident})
    assert await pm._signal(ROOM, KEY, now)
    asked = await requests(sqlite_db)
    assert len(asked) == 1 and asked[0].to_agent == "dot"
    async with sqlite_db() as db:
        reviews = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == KEY, RoomTaskEventRow.kind == "watchdog_action")))
        assert reviews[-1].data["block_review"] and reviews[-1].data["reviewer_instance"] == ident
        card = await db.get(RoomTaskRow, (ROOM, KEY))
        assert card.status == "blocked"
        prior = {**reviews[-1].data, "id": reviews[-1].id}
    await post_message(
        room=ROOM, message_id="factual-reply", from_agent="dot",
        from_session=SESSIONS[0], instance=registration["instance"],
        task_id=KEY, in_reply_to=asked[0].message_id, status="blocked",
        body="Помеха сохраняется.",
    )
    async with sqlite_db() as db:
        card = await db.get(RoomTaskRow, (ROOM, KEY))
        assert await block_review_reply.acknowledged(db, card, prior)
