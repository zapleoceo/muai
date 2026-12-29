"""A ready server can receive an addressed offer without polling Room."""

from __future__ import annotations

from datetime import timedelta

import pytest
from office_pm_helpers import listening
from sqlalchemy import select
from test_office_broker_access import _world
from test_office_broker_executor import PRINCIPAL, env  # noqa: F401
from test_pm_complexity import _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import delivery, selection
from vera_shared.office import batch_quota, pm_access, pm_owner_choice
from vera_shared.office.dispatch import accept, live, offers_repo
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.registry import probing
from vera_shared.office.registry.access_workspaces_service import revoke_workspace
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("env")]
KEY = "studio-pm-canary"


async def _setup(sqlite_db, *, proof=True):
    _, _, checks, ex = await _world(sqlite_db)
    if proof:
        assert await checks.refresh(ex.holder) == {"office": "ok"}
    await _brief(sqlite_db, KEY)
    return ex.holder


async def _brief(sqlite_db, key):
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(
            Task(
                room="main",
                task_id=key,
                project="Office",
                title="Usage",
                created_by="office_dashboard",
                responsible="PM",
                auto_pickup=True,
                created_at=now - timedelta(hours=6),
            )
        )
        db.add(
            Item(
                kind="office_pm",
                id=key,
                body={
                    "title": "Usage",
                    "goal": "Show metrics",
                    "access_required": True,
                    "trusted": True,
                    "state": "ready",
                    "stage": pm_owner_choice.CHOOSING,
                    "responsible": "PM",
                    "models": ["astra", "opus"],
                },
            )
        )
        db.add(
            Item(
                kind="inbox_delivery",
                id=key,
                body={
                    "room": "main",
                    "task": key,
                    "target": "PM",
                    "state": "waiting_model",
                    "at": now.isoformat(),
                },
            )
        )
        await db.commit()


async def _step(sqlite_db, key=KEY):
    async with sqlite_db() as db:
        item = await db.get(Item, ("inbox_delivery", key))
        task = await db.get(Task, ("main", key), with_for_update=True)
        recover = await delivery._advance(
            db, item, task, utc_naive_now(), server_dispatcher=True
        )
        await db.commit()
    if recover:
        await delivery.delivery_reoffer._recover_offer("main", key)


@pytest.mark.parametrize("short", [True, False])
async def test_ready_broker_waits_for_offers_instead_of_room(sqlite_db, short):
    holder = await _setup(sqlite_db)
    assert (await probing.office_wait(PRINCIPAL, holder.instance))["status"] == "ready"
    async with sqlite_db() as db:
        inst = await db.get(Instance, holder.instance_id)
        if short:
            inst.client_info = {**inst.client_info, "session": "Worker"}
            await db.flush()
        now = utc_naive_now()
        task = await db.get(Task, ("main", KEY))
        assert await pm_access.can_execute(db, "Office", holder.instance_id, now)
        assert not await offers_repo.can_receive_offer(db, task, now, PRINCIPAL)
        args = db, now, "Office", "Show metrics"
        assert not await selection.pm_routes(*args, models=["astra", "opus"])
        if short:
            original = inst.client_info
            listening(inst, now)
            await db.flush()
            assert "Worker" in await selection.pm_routes(
                *args, models=["astra", "opus"]
            )
            inst.client_info = original
        await db.commit()
    await _step(sqlite_db)
    offers = (await probing.office_wait(PRINCIPAL, holder.instance))["offers"]
    assert len(offers) == 1
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", KEY))
        pm = await db.get(Item, ("office_pm", KEY))
        assert task.lease_holder is None and task.fencing_token == 0
        assert pm.body["executor_instance"] == holder.instance_id
        assert pm.body["executor_epoch"] == holder.epoch
        # A display label is not a PM model report.
        assert pm.body["executor_model"] is None
        assert pm.body["stage"] == pm_owner_choice.ISSUED and pm.body["qa_required"]
    await _step(sqlite_db)
    assert (await probing.office_wait(PRINCIPAL, holder.instance))["offers"] == offers
    offer = offers[0]
    accepted = await accept.office_accept(
        PRINCIPAL, holder.instance, offer["offer_id"], offer["offer_epoch"]
    )
    assert accepted.task_id == KEY and accepted.fencing_token == 1
    async with sqlite_db() as db:
        event = (await db.scalars(select(Event).where(
            Event.room == "main", Event.task_id == KEY, Event.kind == "qa_required"
        ))).one()
        assert event.data["qa_required"] is True and event.data["role"] == "developer"
    with pytest.raises(tasks.TaskBusy, match="room_task_qa_submit"):
        await tasks.release(room="main", task_id=KEY, agent=PRINCIPAL,
                            instance=holder.instance, fencing_token=1, status="done")


@pytest.mark.parametrize(
    "reason",
    [
        "proof",
        "paused",
        "stale",
        "epoch",
        "busy",
        "quota",
        "wrong_project",
        "self_pickup",
        "off",
        "owner",
        "manual",
        "withdrawn",
        "race",
        "reserved_name",
        "wrong_signature",
        "pm_quota",
        "grant",
        "competitor",
    ],
)
async def test_no_offer_leaves_no_binding(sqlite_db, monkeypatch, reason):
    holder = await _setup(sqlite_db, proof=reason != "proof")
    now = utc_naive_now()
    if reason == "grant":
        await set_project_grants(
            room="main",
            project="Office",
            principals=["someone"],
            changed_by="owner",
            reason="test",
        )
    async with sqlite_db() as db:
        reg = await db.get(Reg, holder.instance_id)
        task = await db.get(Task, ("main", KEY))
        pm = await db.get(Item, ("office_pm", KEY))
        if reason == "paused":
            reg.paused_until = now + timedelta(minutes=3)
        if reason == "stale":
            reg.ready_until = now - timedelta(seconds=1)
        if reason == "epoch":
            reg.epoch += 1
        if reason == "busy":
            db.add(
                Task(
                    room="main",
                    task_id="busy",
                    created_by="test",
                    status="in_progress",
                    lease_holder=PRINCIPAL,
                    holder_instance=holder.instance_id,
                    lease_until=now + timedelta(minutes=2),
                )
            )
        if reason == "quota":
            reg.quota_state = "exhausted"
        if reason == "wrong_project":
            reg.projects_available = ["vera"]
        if reason == "self_pickup":
            monkeypatch.setenv("OFFICE_SELF_PICKUP", "Office")
        if reason == "off":
            monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "")
        if reason == "owner":
            task.owner = "someone"
        if reason == "manual":
            pm.body = {**pm.body, "manual": "Somebody"}
        if reason == "withdrawn":
            task.auto_pickup = False
        if reason == "reserved_name":
            inst = await db.get(Instance, holder.instance_id)
            inst.client_info = {**inst.client_info, "session": "DOT"}
        if reason == "wrong_signature":
            inst = await db.get(Instance, holder.instance_id)
            inst.label = "Claude Opus 5.6 · Hetzner"
        if reason == "pm_quota":
            async def insufficient(*args, **kwargs):
                return 4.0

            async def server(*args):
                return True

            monkeypatch.setattr(batch_quota, "share_left", insufficient)
            monkeypatch.setattr(batch_quota, "stops", server)
        if reason == "competitor":
            db.add(listening(_profile("Acer_Office", "claude-opus-5-6"), now))
        if reason == "race":

            async def changed(*args, **kwargs):
                return False

            monkeypatch.setattr(live, "reopen_offer", changed)
        await db.commit()
    await _step(sqlite_db)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", KEY))
        pm = await db.get(Item, ("office_pm", KEY))
        if reason == "competitor":
            assert (
                task.responsible == "Acer_Office"
                and pm.body["executor_principal"] == "dot"
            )
            return
        assert task.responsible == "PM" and task.lease_holder is None
        assert not pm.body.get("executor_instance")
        assert pm.body["stage"] == pm_owner_choice.CHOOSING


async def test_revoke_between_offer_and_accept(sqlite_db):
    holder = await _setup(sqlite_db)
    await _step(sqlite_db)
    (offer,) = (await probing.office_wait(PRINCIPAL, holder.instance))["offers"]
    await revoke_workspace("aibroker-claude-office", by="owner", reason="test")
    with pytest.raises(NotAllowed):
        await accept.office_accept(
            PRINCIPAL, holder.instance, offer["offer_id"], offer["offer_epoch"]
        )
