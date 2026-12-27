"""Server-routed Office device task and silent listener, end to end in SQLite."""
from datetime import timedelta

import pytest
from office_pm_helpers import listening
from sqlalchemy import select
from test_office_workspace_revocation import accepted
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import (
    delivery,
    delivery_accept,
    delivery_issue,
    pickup_backoff,
)
from vera_shared.office import device_route, pm_lease_refusal, pm_presence, task_intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.registry.access_workspaces_service import revoke_workspace
from vera_shared.room import tasks
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_queue import next_task
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _setup(sqlite_db, monkeypatch, machine):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setenv("OFFICE_AUTO_PICKUP", "1")
    ident, handle, epoch, _ = await accepted()
    made = await task_intake.submit(
        OfficePrincipal("dot", "Vera"), key="synthetic-machine", title="Проверка",
        body=f"Проверь состояние на ноутбуке {machine}.", origin={"channel": "chatgpt"},
        result_recipient={"channel": "chatgpt"})
    now = utc_naive_now()
    async with sqlite_db() as db:
        inst = await db.get(Instance, ident)
        inst.client_info = {"session": "Local", "executor_model": "gpt-6.3-astra",
                            pm_presence.LISTENER: {"session": "Local", "epoch": epoch,
                            "room": "main", "at": now.isoformat()}}
        inst.last_seen_at = now
    return made["task_id"], ident, handle, epoch, now


async def test_live_device_requires_matching_epoch_and_receipt(sqlite_db, monkeypatch):
    key, ident, handle, epoch, now = await _setup(sqlite_db, monkeypatch, "Acer")
    ticket = Item(kind="inbox_delivery", id="test", body={"at": now.isoformat()})
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        for offset in (1, 4):
            await delivery._advance(db, ticket, task, now + timedelta(seconds=offset), server_dispatcher=True)
        assert task.responsible == "Local" and ticket.body["state"] == "sent"
        msgs = (await db.scalars(select(Message).where(Message.to_agent == "claude"))).all()
        assert len(msgs) == 1 and msgs[0].body.startswith("Local,")
        for wrong in (None, LeaseIdentity(ident, epoch + 1), LeaseIdentity("other", epoch)):
            assert await pm_lease_refusal.refusal(db, task, now, "claude", "Local", wrong)
        for principal, session in (("dot", "Local"), ("claude", None), ("claude", "Other")):
            assert await pm_lease_refusal.refusal(db, task, now, principal, session,
                                           LeaseIdentity(ident, epoch))
        assert not await delivery_accept._accepted(db, task, now)
    await tasks.claim(room="main", task_id=key, agent="claude", session="Local",
                      instance=handle, lease_seconds=60)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        await delivery._advance(db, ticket, task, now + timedelta(seconds=6), server_dispatcher=True)
        assert ticket.body["state"] == "accepted"
        task.holder_epoch += 1
        assert not await delivery_accept._accepted(db, task, now)


@pytest.mark.parametrize("machine", ["Acer", "Asus"])
async def test_wait_without_matching_workspace(sqlite_db, monkeypatch, machine):
    key, ident, _handle, epoch, now = await _setup(sqlite_db, monkeypatch, machine)
    if machine == "Acer":
        await revoke_workspace("ws-acer", by="owner", reason="test")
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = Item(kind="inbox_delivery", id="test", body={"at": now.isoformat()})
        await delivery._advance(db, ticket, task, now, server_dispatcher=True)
        assert ticket.body["state"] == "waiting_executor" and ticket.body["reason"]
        assert not await db.scalar(select(Message).where(Message.to_agent.is_not(None)))
        assert await pm_lease_refusal.refusal(db, task, now, "claude", "Local", LeaseIdentity(ident, epoch))


@pytest.mark.parametrize(("wording", "machine", "state"), [
    ("Acer или Asus", "acer|asus", "sent"), ("Acer и Asus", "?", "waiting_executor")])
async def test_bound_card_for_two_devices(sqlite_db, monkeypatch, wording, machine, state):
    key, ident, _, epoch, now = await _setup(sqlite_db, monkeypatch, wording)
    ticket = Item(kind="inbox_delivery", id="pair", body={"at": now.isoformat()})
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        assert await device_route.requested_machine(db, task) == machine
        await delivery._advance(db, ticket, task, now, server_dispatcher=True)
        assert ticket.body["state"] == state
        refused = await pm_lease_refusal.refusal(db, task, now, "claude", "Local", LeaseIdentity(ident, epoch))
        assert bool(refused) is (machine == "?")
        if machine == "?":
            assert "устройства acer и asus" in ticket.body["reason"]
        (await db.get(Reg, ident)).machine = "LAB-7"
        await db.flush()
        assert await pm_lease_refusal.refusal(db, task, now, "claude", "Local", LeaseIdentity(ident, epoch))


async def test_missed_request_can_retry_after_fresh_poll(sqlite_db, monkeypatch):
    key, ident, _, epoch, now = await _setup(sqlite_db, monkeypatch, "Acer")
    ticket = Item(kind="inbox_delivery", id="retry", body={"at": now.isoformat()})
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        await delivery._advance(db, ticket, task, now, server_dispatcher=True)
        deadline = now + delivery_issue.ACK
        who = LeaseIdentity(ident, epoch)
        assert await pm_lease_refusal.refusal(db, task, deadline, "claude", "Local", who)
        for at in (deadline, deadline + timedelta(seconds=5), deadline + delivery_issue.ACK):
            await delivery._advance(db, ticket, task, at, server_dispatcher=True)
            assert ticket.body["state"] == "waiting_executor"
        inst = await db.get(Instance, ident)
        inst.client_info = {**inst.client_info, pm_presence.LISTENER: {
            "session": "Local", "epoch": epoch, "room": "main", "at": at.isoformat()}}
        inst.last_seen_at = at
        await db.flush()
        for offset in (1, 5):
            await delivery._advance(db, ticket, task, at + timedelta(seconds=offset),
                                    server_dispatcher=True)
        assert ticket.body["state"] == "sent" and not ticket.body["device_missed"]
        sent = await db.scalars(select(Message.message_id).where(Message.to_agent == "claude"))
        assert len(set(sent)) == 2


async def test_device_requests_slow_down_for_a_silent_session(sqlite_db, monkeypatch):
    key, ident, _, _, at = await _setup(sqlite_db, monkeypatch, "Acer")
    ticket = Item(kind="inbox_delivery", id="slow", body={"at": at.isoformat()})
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))

        async def step(moment):
            inst = await db.get(Instance, ident)
            listening(inst, moment).last_seen_at = moment
            await db.flush()
            await delivery._advance(db, ticket, task, moment, server_dispatcher=True)
            return ticket.body["state"]

        assert await step(at) == "sent"
        for pause in pickup_backoff.PAUSES[:2]:
            at += delivery_issue.ACK
            assert await step(at) == "waiting_executor"
            assert await step(at + pause - timedelta(seconds=1)) == "waiting_executor"
            at += pause
            assert await step(at) == "sent"
        assert ticket.body[pickup_backoff.MISSES]["Local"]["count"] == 2


@pytest.mark.parametrize("change", ["archive", "pause", "machine", "session", "revoke"])
async def test_recheck_after_send(sqlite_db, monkeypatch, change):
    key, ident, handle, epoch, now = await _setup(sqlite_db, monkeypatch, "Acer")
    ticket = Item(kind="inbox_delivery", id="check", body={"at": now.isoformat()})
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        await delivery._advance(db, ticket, task, now, server_dispatcher=True)
        assert ticket.body["state"] == "sent"
        inst = await db.get(Instance, ident)
        reg = await db.get(Reg, ident)
        if change == "archive":
            inst.client_info = {**inst.client_info, pm_presence.KEY: {
                "epoch": epoch, "status": "archived"}}
        elif change == "pause":
            reg.paused_until = now + timedelta(minutes=5)
        elif change == "machine":
            reg.machine = "asus"
        elif change == "session":
            inst.client_info = {**inst.client_info, "session": "Changed"}
    if change == "revoke":
        await revoke_workspace("ws-acer", by="owner", reason="test")
    assert await next_task(room="main", agent="claude", project="Vera", session="Local",
                           account=None, instance=handle, lease_seconds=60) is None
    with pytest.raises(tasks.TaskBusy):
        await tasks.claim(room="main", task_id=key, agent="claude", session="Local",
                          instance=handle, lease_seconds=60)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        await delivery._advance(db, ticket, task, now + timedelta(seconds=4), server_dispatcher=True)
        assert ticket.body["state"] == "waiting_executor" and not task.lease_holder


async def test_only_automatic_ordinary_intake(sqlite_db, monkeypatch):
    key, *_ = await _setup(sqlite_db, monkeypatch, "Acer")
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        for text in ("Уточнить на ПК Windows", "source_device=acer", "на компьютереPython"):
            task.next_action = text
            assert await device_route.requested_machine(db, task) is None
        task.next_action = "device=lab-1"
        assert await device_route.requested_machine(db, task) == "lab-1"
        task.project = "Veranda"
        assert await device_route.requested_machine(db, task) is None
        task.project, task.auto_pickup = "Vera", False
        assert await device_route.requested_machine(db, task) is None
        task.auto_pickup, task.responsible = True, "Manual"
        await record_event(db, room="main", task_id=key, kind="metadata_updated",
                           agent="owner", source_kind="human",
                           data={"after": {"responsible": "Manual"}})
        assert await device_route.requested_machine(db, task) is None
        assert not await pm_lease_refusal.refusal(db, task, utc_naive_now(), "dot", "Manual", None)


async def test_existing_legacy_lease_can_return(sqlite_db, monkeypatch):
    key, *_ = await _setup(sqlite_db, monkeypatch, "Acer")
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        task.lease_holder, task.status, task.fencing_token = "vera", "in_progress", 1
        task.lease_until = utc_naive_now() + timedelta(minutes=5)
        task.responsible = "Server_Dispatcher"
    held = await tasks.claim(room="main", task_id=key, agent="vera", lease_seconds=60)
    assert held["fencing_token"] == 1
    returned = await tasks.release(room="main", task_id=key, agent="vera",
                                   fencing_token=1, status="open")
    assert not returned["lease_holder"] and returned["status"] == "open"
    with pytest.raises(tasks.TaskBusy):
        await tasks.claim(room="main", task_id=key, agent="vera", lease_seconds=60)


async def test_recent_message_without_listener_cannot_route(sqlite_db, monkeypatch):
    key, ident, _, _, now = await _setup(sqlite_db, monkeypatch, "Acer")
    async with sqlite_db() as db:
        inst = await db.get(Instance, ident)
        inst.client_info = {"session": "Local", "executor_model": "gpt-6.3-astra"}
        db.add(Message(room="main", message_id="prior", from_agent="claude",
                       from_session="Local", body="prior", created_at=now))
        await db.flush()
        task = await db.get(Task, ("main", key))
        ticket = Item(kind="inbox_delivery", id="prior", body={"at": now.isoformat()})
        await delivery._advance(db, ticket, task, now, server_dispatcher=True)
        assert ticket.body["state"] == "waiting_executor"
        assert not await db.scalar(select(Message).where(Message.to_agent.is_not(None)))


async def test_unrelated_room_task_with_device_text_needs_a_known_session(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    await tasks.open_task(room="main", task_id="plain", agent="vera", project="Vera",
                          title="На ноутбуке Acer", paths=None, priority=1, auto_pickup=True)
    with pytest.raises(TaskBusy, match="устройство"):
        await tasks.claim(room="main", task_id="plain", agent="vera", lease_seconds=60)
    held = await tasks.claim(room="main", task_id="plain", agent="dot", session="Acer_Vera", lease_seconds=60)
    assert held["status"] == "in_progress"


async def test_voice_request_with_a_device_still_reaches_the_voice_dispatcher(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    await tasks.open_task(room="main", task_id="help-vc-1", agent="vera", project="Vera",
                          title="Проверь звук на Acer", paths=None, priority=1, auto_pickup=True)
    held = await next_task(room="main", agent="vera", project="Vera", session=None, account=None, lease_seconds=60,
                           created_by="vera", skip_origin=("office_dashboard", "vera-inbox-"),
                           skip_office_intake=True)
    assert held and held["task_id"] == "help-vc-1"
