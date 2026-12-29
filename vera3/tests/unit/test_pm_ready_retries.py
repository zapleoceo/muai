"""An unchanged lack of capacity is a reason to retry selection, not to notify again."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_supervision
from dashboard.console.inbox import delivery_recovery
from office_pm_helpers import pm_test_route
from sqlalchemy import select
from test_inbox_delivery_recovery import event, task
from test_inbox_dispatch import add
from test_inbox_recovery import configure
from test_office_broker_access import _world
from test_office_broker_executor import env  # noqa: F401
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import selection
from vera_shared.office import pm_owner_choice
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = "studio-busy"


async def setup(sqlite_db, now, mode="retry"):
    await configure()
    row = task(KEY)
    row.created_by, row.project, row.responsible = "office_dashboard", "aibroker", "PM"
    row.created_at = now - timedelta(hours=1)
    policy = {"title": "Usage", "goal": "Subscription statistics", "state": "ready",
              "stage": pm_owner_choice.CHOOSING, "access_required": True, "responsible": "PM",
              "models": ["astra", "opus"], "trusted": True}
    ticket = {"room": "main", "task": KEY, "target": "PM", "state": "waiting_model",
              "at": jobs.stamp(row.created_at), "due": jobs.stamp(now + timedelta(seconds=15))}
    if mode == "lease":
        row.lease_holder, row.lease_until = "Panel", now + timedelta(minutes=4)
    if mode == "fenced":
        ticket["fence"] = "worker"
    if mode == "paused":
        row.waiting_reason, row.waiting_until = "hold", now + timedelta(hours=1)
    if mode == "sent":
        ticket.update(state="sent", deadline=jobs.stamp(now + timedelta(minutes=4)))
    if mode == "held":
        ticket["wait_until"] = jobs.stamp(now + timedelta(minutes=4))
    if mode == "unprepared":
        policy["stage"] = pm_owner_choice.UNPREPARED
    if mode == "dependency":
        row.depends_on = ["missing"]
    if mode == "manual":
        policy["manual"] = "Panel"
    await add(sqlite_db, row, event(KEY, "created", id=1, at=row.created_at),
              event(KEY, "watchdog_action", id=2, agent="watchdog", at=now - timedelta(minutes=1),
                    data={"action": "pm_followup", "state": "unassigned", "delivery": "waiting_model",
                          "due": jobs.stamp(now + timedelta(minutes=14))}),
              Item(kind="office_pm", id=KEY, body=policy), Item(kind=jobs.DELIVERY, id="1", body=ticket))


async def test_each_pass_retries_busy_brief_without_duplicate_request(sqlite_db, monkeypatch):
    now = utc_naive_now()
    await setup(sqlite_db, now)

    async def busy(*args, lacking, **kwargs):
        lacking[selection.BUSY] = 2
        return {}

    routes = AsyncMock(side_effect=busy)
    monkeypatch.setattr(selection, "pm_routes", routes)
    monkeypatch.setattr(delivery_recovery, "utc_naive_now", lambda: now)
    for n in (1, 2):
        await pm_supervision.reconcile_office(now)
        assert routes.await_count == n
        async with sqlite_db() as db:
            job = await db.get(Item, (jobs.DELIVERY, "1"))
            assert job.body["pm_recheck"]["count"] == n
            assert job.body["pm_recheck"]["at"] == jobs.stamp(now)
            assert "подходящие заняты — 2" in job.body["reason"]
            assert job.body["reason"].count("Подбор повторится автоматически.") == 1
            assert not await db.scalar(select(RoomMessageRow))
        now += timedelta(minutes=1)
    async with sqlite_db() as db:
        notices = list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "watchdog_action")))
        assert len(notices) == 2  # seeded event and one new reason
        routes.return_value = {"Panel": await pm_test_route(db, "Panel")}
    routes.side_effect = None
    await pm_supervision.reconcile_office(now)
    await pm_supervision.reconcile_office(now + timedelta(seconds=1))
    assert routes.await_count == 3
    async with sqlite_db() as db:
        job = await db.get(Item, (jobs.DELIVERY, "1"))
        assert job.body["state"] == "sent"
        row = await db.get(RoomTaskRow, ("main", KEY))
        assert row.responsible == "Panel" and not row.lease_holder
        assert len(list(await db.scalars(select(RoomMessageRow)))) == 1


@pytest.mark.parametrize("mode", ["lease", "fenced", "paused", "sent", "held", "unprepared", "dependency", "manual"])
async def test_retry_guards(sqlite_db, monkeypatch, mode):
    now = utc_naive_now()
    await setup(sqlite_db, now, mode)
    routes = AsyncMock(return_value={})
    monkeypatch.setattr(selection, "pm_routes", routes)
    await pm_supervision.reconcile_office(now)
    routes.assert_not_awaited()
    async with sqlite_db() as db:
        assert not await db.scalar(select(RoomMessageRow))


@pytest.mark.usefixtures("env")
async def test_live_offer_is_not_replaced(sqlite_db, monkeypatch):
    _, _, _, executor = await _world(sqlite_db)
    now = utc_naive_now()
    await setup(sqlite_db, now)
    expires = now + timedelta(minutes=4)
    await add(sqlite_db, Offer(offer_id="live", room="main", task_id=KEY,
                              executor_id=executor.holder.instance_id, round=1, offer_epoch=1, expires_at=expires))
    routes = AsyncMock(return_value={})
    monkeypatch.setattr(selection, "pm_routes", routes)
    await pm_supervision.reconcile_office(now)
    routes.assert_not_awaited()
    async with sqlite_db() as db:
        offer = (await db.scalars(select(Offer).where(Offer.task_id == KEY))).one()
        assert offer.offer_id == "live" and offer.state == "sent" and offer.expires_at == expires
        assert not await db.scalar(select(RoomMessageRow))
