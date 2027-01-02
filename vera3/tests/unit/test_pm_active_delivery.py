"""PM dispatches overdue work without a second human reminder or fake acceptance."""
from datetime import datetime, timedelta

import pytest
from dashboard import pm_supervision
from dashboard.console.inbox import delivery_recovery
from office_pm_helpers import listen
from sqlalchemy import select
from test_inbox_delivery_recovery import event, task
from test_inbox_dispatch import add
from test_inbox_recovery import configure
from test_inbox_routing import here
from test_pm_complexity import SONNET
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import pickup_backoff
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def test_batch_beyond_four_without_shared_account(sqlite_db):
    await configure()
    now = utc_naive_now()
    rows = []
    for i in range(1, 26):
        key = f"batch-{i}"
        row = task(key, next_checkpoint_at=now - timedelta(minutes=3))
        row.project = "personal"
        rows.extend([row, event(key, "created", id=i)])
    await add(sqlite_db, *rows)
    assert len(await pm_supervision.reconcile_office(now)) == 25
    assert not await pm_supervision.reconcile_office(now + timedelta(minutes=1))
    # The cards are checked again, but an unchanged result is not written a second time.
    for minutes in (16, 32):
        assert len(await pm_supervision.reconcile_office(now + timedelta(minutes=minutes))) == 25
        assert not await pm_supervision.reconcile_office(now + timedelta(minutes=minutes + 1))
    async with sqlite_db() as db:
        assert not await db.scalar(select(RoomMessageRow))
        events = list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "watchdog_action")))
        assert len(events) == 25
        assert all(e.data["delivery"] == "waiting_executor" and "на связи нет сессии" in e.text for e in events)
        assert all(not r.lease_holder and r.responsible == SERVER_DISPATCHER
                   for r in await db.scalars(select(RoomTaskRow)))


@pytest.mark.parametrize("mode", ["expired", "fenced", "early", "held", "paused", "manual", "dependency"])
async def test_direct_dispatch_rechecks_guards(sqlite_db, mode):
    await configure()
    now = utc_naive_now()
    name = "DOT"
    await register_instance(principal="dot", label=name, session=name, client_info={"executor_model": SONNET})
    await listen(sqlite_db, name)
    row = task("verify")
    row.project = "personal"
    row.auto_pickup = mode != "manual"
    if mode == "dependency":
        row.depends_on = ["missing"]
    deadline = now + timedelta(minutes=1 if mode == "early" else -1)
    body = {"room": "main", "task": "verify", "at": jobs.stamp(now - timedelta(minutes=4)),
            "state": "sent", "target": row.responsible, "deadline": jobs.stamp(deadline)}
    if mode == "held":
        body["wait_until"] = jobs.stamp(now + timedelta(minutes=5))
    if mode == "fenced":
        body["fence"] = "live"
    if mode == "paused":
        ld = delivery_recovery.live_dispatcher
        await add(sqlite_db, Item(kind=ld.CONTROL_KIND, id=ld.KEY, body={"mode": "paused"}))
    await add(sqlite_db, row, event("verify", "created", id=49), here(name, "dot"),
              Item(kind=jobs.DELIVERY, id="49", body=body))
    assert await delivery_recovery.recheck_delivery("main", "verify", dispatch=True) == (mode == "expired")
    assert not await delivery_recovery.recheck_delivery("main", "verify", dispatch=True)
    async with sqlite_db() as db:
        current = await db.get(RoomTaskRow, ("main", "verify"))
        ticket = await db.get(Item, (jobs.DELIVERY, "49"))
        assert not current.lease_holder
        if mode == "expired":
            assert current.responsible == name and ticket.body["state"] == "sent"
            assert ticket.body["recipient"] == "dot"
        else:
            assert ticket.body == body


@pytest.mark.parametrize(("misses", "pause"), [(1, timedelta(minutes=15)), (3, pickup_backoff.RETRY)])
async def test_exhausted_card_is_reviewed_less_often(sqlite_db, misses, pause):
    await configure()
    name = "Silent"
    joined = await register_instance(principal="claude", label=name, session=name,
                                     client_info={"executor_model": SONNET})
    now = utc_naive_now()
    row = task("review")
    row.project, row.responsible = "Vera", SERVER_DISPATCHER
    await add(sqlite_db, row, event("review", "created", id=50),
              Grant(room="main", project="muai", version=1, principals=["claude"], changed_by="owner", reason="test"),
              Item(kind=jobs.DELIVERY, id="50", body={
                  "room": "main", "task": "review", "at": jobs.stamp(now), "state": "waiting_executor",
                  "target": SERVER_DISPATCHER, pickup_backoff.MISSES: {name: {
                      "count": misses, "at": jobs.stamp(now - timedelta(minutes=1)),
                      "binding": [joined["instance_id"], joined["epoch"]]}}}))
    before = utc_naive_now()
    assert await delivery_recovery.recheck_delivery("main", "review", dispatch=True)
    after = utc_naive_now()
    async with sqlite_db() as db:
        ticket = await db.get(Item, (jobs.DELIVERY, "50"))
        assert ticket.body["state"] == "waiting_executor"
        assert bool(ticket.body.get(pickup_backoff.EXHAUSTED)) == (misses == 3)
        followup = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "watchdog_action"))
        assert before + pause <= datetime.fromisoformat(followup.data["due"]) <= after + pause
