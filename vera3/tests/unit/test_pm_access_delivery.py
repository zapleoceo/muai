"""New PM assignments require current project evidence, not historical watchers."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm as pm
from dashboard.console.inbox import delivery, selection
from dashboard.console.studio_team import state as st
from office_pm_helpers import listen, listening, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_office_pm import retry
from test_pm_complexity import SONNET, _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_models
from vera_shared.room import task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def _grant(version, *names):
    return Grant(room="main", project="vera", principals=list(names), version=version,
                 changed_by="owner", reason="synthetic")


def _reg(name, runtime="Room MCP"):
    return Reg(executor_id=name, principal="dot", epoch=1, runtime=runtime, machine="Acer")


@pytest.mark.parametrize(("project", "principal", "name"), [
    ("personal", "dot", "Dev_Terra"), ("family", "dot", "Acer_Inbox"),
    ("family", "codex", "Developer"), ("personal", "dot", "DOT"),
])
async def test_shared_grant_never_makes_a_developer_private(sqlite_db, project, principal, name):
    key = "private-test"
    instance = await register_instance(principal=principal, label=name, session=name,
                                       client_info={"executor_model": SONNET})
    await add(sqlite_db, Grant(room="main", project=project, principals=[principal], version=1,
                              changed_by="owner", reason="synthetic"),
              here(name, principal), RoomTaskRow(room="main", task_id=key, project=project,
              responsible=name, created_by="office_dashboard", auto_pickup=True))
    now = utc_naive_now()
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        item = Item(kind="inbox_delivery", id=key, body={
            "room": "main", "task": key, "at": now.isoformat(), "target": name, "state": "sent",
            "sent_at": now.isoformat(), "recipient": principal, "verify_access": True,
            "deadline": (now + delivery.ACK).isoformat()})
        db.add(item)
        assert not await selection.pm_routes(db, now, project, "test", access_required=True, skip_task=key)
        assert not await pm_models.eligible(db, task, now, [instance["instance_id"]])
        await delivery._advance(db, item, task, now, server_dispatcher=True)
        assert item.body["state"] == "waiting_executor" and "deadline" not in item.body
        assert task.responsible == "Server_Dispatcher" and not task.lease_holder
        await db.commit()
    args = {"room": "main", "agent": principal, "session": name, "instance": instance["instance"],
            "lease_seconds": 120}
    assert not await task_queue.next_task(**args, project=project, account=None)
    with pytest.raises(tasks.TaskBusy, match="Личный контур"):
        await tasks.claim(**args, task_id=key)


async def test_project_grant_reroutes_without_waking_old_sessions(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "claude"), here("Acer_Panel"), _profile("Acer_Panel", SONNET),
              here("Archive", "claude", minutes=16), _profile("Archive", SONNET, "claude"))
    key = await pm.enqueue(task_id="access-demo", title="Пульт", goal="Добавить поле",
                           project="Vera", trusted=True)
    await pm.tick()
    wait = await st.require(pm.KIND, key)
    assert wait["state"] == "retry" and "доступ" in wait["reason"]
    await add(sqlite_db, here("Live", "claude"),
              listening(_profile("Live", SONNET, "claude"), utc_naive_now()))
    await retry(key)
    ready = await st.require(pm.KIND, key)
    assert ready["responsible"] == "Live" and ready["executor_principal"] == "claude"
    await add(sqlite_db, _grant(2, "dot"))
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        now = utc_naive_now()
        ticket = Item(kind="inbox_delivery", id=key, body={"state": "sent", "target": "Live",
                      "at": now.isoformat(), "deadline": (now + timedelta(seconds=90)).isoformat()})
        await delivery._advance(db, ticket, task, now)
        assert task.responsible == "Acer_Panel" and ticket.body["state"] == "sent"
    assert broker.await_count == 1


async def test_rank_and_decline(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "dot"))
    for name, runtime, minutes in (("Acer_Panel", "aibroker-paid", 2),
                                   ("Quick", "aibroker-paid", 0), ("Local", "Room MCP", 3)):
        await add(sqlite_db, listening(_profile(name, SONNET), utc_naive_now()), here(name, minutes=minutes))
        await add(sqlite_db, _reg(name, runtime))
    key = await pm.enqueue(task_id="decline-demo", title="Пульт", goal="Добавить поле",
                           project="Vera", trusted=True)
    await pm.tick()
    assert (await st.require(pm.KIND, key))["responsible"] == "Acer_Panel"
    now = utc_naive_now()
    await add(sqlite_db, Offer(offer_id="no", room="main", task_id=key, executor_id="Acer_Panel",
                              round=1, offer_epoch=1, state="declined", expires_at=now, answered_at=now))
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        ticket = Item(kind="inbox_delivery", id=key, body={"state": "sent", "target": task.responsible,
                      "at": now.isoformat(), "deadline": (now + timedelta(seconds=90)).isoformat()})
        await delivery._advance(db, ticket, task, utc_naive_now())
        assert task.responsible == "Local"
        # Recovery of an unclaimed assignment must send one genuinely new request.
        ticket.body = {"state": "queued", "at": now.isoformat(), "attempt": 6}
        await delivery._advance(db, ticket, task, utc_naive_now())
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        task.lease_holder = "dot"
        task.lease_until = now + timedelta(minutes=1)
        task.holder_session = "Local"
        await delivery._advance(db, ticket, task, utc_naive_now())
        assert task.responsible == "Local" and ticket.body["state"] == "accepted"
    assert broker.await_count == 1


async def test_external_assessment_does_not_need_a_checkout(sqlite_db):
    await add(sqlite_db, _grant(1, "other"), _profile("Acer_Vera", SONNET), here("Acer_Vera"))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Оценить сигнал",
                                           access_required=False)
        assert list(routes) == ["Acer_Vera"]


async def test_pm_retries_the_only_executor_after_a_new_signal(sqlite_db, monkeypatch):
    subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "dot"), _profile("Acer_Panel", SONNET), here("Acer_Panel"))
    key = await pm.enqueue(task_id="one-executor", title="Пульт", goal="Добавить поле",
                           project="Vera", trusted=True)
    await pm.tick()
    assert (await st.require(pm.KIND, key))["responsible"] == "Acer_Panel"
    deadline = utc_naive_now()
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        ticket = Item(kind="inbox_delivery", id=key, body={
            "state": "sent", "target": task.responsible, "at": (deadline - delivery.ACK).isoformat(),
            "deadline": deadline.isoformat(), "attempt": 3,
        })
        await delivery._advance(db, ticket, task, deadline)
        assert ticket.body["state"] == "waiting_model"
        await delivery._advance(db, ticket, task, deadline + delivery.ACK)
        assert ticket.body["state"] == "waiting_model"
        fresh = here("Acer_Panel")
        fresh.message_id = "new-signal"
        fresh.created_at = deadline + timedelta(seconds=5)
        db.add(fresh)
        await db.flush()
        await delivery._advance(db, ticket, task, deadline + timedelta(seconds=6))
        assert ticket.body["state"] == "waiting_model"
        await delivery._advance(db, ticket, task, deadline + delivery.ACK)
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        assert ticket.body["recipient"] == "dot" and ticket.body["unanswered"] == []


async def test_server_routes_existing_vera_card_to_a_granted_session(sqlite_db):
    instance = await register_instance(principal="claude", label="NewVeraExecutor",
                                       session="NewVeraExecutor", client_info={"executor_model": SONNET})
    await listen(sqlite_db, "NewVeraExecutor")
    now = utc_naive_now()
    key = "existing-vera"
    await add(sqlite_db, _grant(1, "claude"), here("NewVeraExecutor", "claude"), RoomTaskRow(
        room="main", task_id=key, title="Пульт", next_action="Добавить поле", created_by="dot",
        project="Vera", responsible="Server_Dispatcher", auto_pickup=True))
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        ticket = Item(kind="inbox_delivery", id=key, body={
            "room": "main", "task": key, "at": now.isoformat(), "state": "queued",
        })
        db.add(ticket)
        await delivery._advance(db, ticket, task, utc_naive_now(), server_dispatcher=True)
        assert task.responsible == "NewVeraExecutor" and not task.lease_holder
        assert ticket.body["state"] == "sent" and ticket.body["verify_access"]
        await delivery._advance(db, ticket, task, utc_naive_now(), server_dispatcher=True)
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 3
        await db.commit()
    args = {"room": "main", "project": "Vera", "lease_seconds": 120, "agent": "claude",
            "session": "NewVeraExecutor", "account": None, "instance": instance["instance"]}
    await add(sqlite_db, _grant(2, "other"))
    assert await task_queue.next_task(**args) is None
    await add(sqlite_db, _grant(3, "claude"))
    claimed = await task_queue.next_task(**args)
    assert claimed and claimed["task_id"] == key
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        ticket = await db.get(Item, ("inbox_delivery", key))
        await delivery._advance(db, ticket, task, utc_naive_now(), server_dispatcher=True)
        assert ticket.body["state"] == "accepted"


async def test_server_retries_a_personal_card_when_its_granted_executor_reconnects(sqlite_db):
    name, key = "InboxReplacement", "vera-inbox-42"
    await register_instance(principal="claude", label=name, session=name,
                            client_info={"executor_model": SONNET})
    await add(sqlite_db,
              Grant(room="main", project="personal", principals=["claude"], version=1,
                    changed_by="owner", reason="synthetic"),
              here(name, "claude"), RoomTaskRow(
                  room="main", task_id=key, title="Личные дела · Telegram · №42",
                  created_by="office_dashboard", project="personal",
                  responsible=name, auto_pickup=True))
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        item = Item(kind="inbox_delivery", id=key, body={
            "room": "main", "task": key, "at": (now - delivery.ACK).isoformat(),
            "target": name, "state": "sent", "recipient": "claude",
            "sent_at": (now - delivery.ACK).isoformat(), "deadline": now.isoformat(),
        })
        db.add(item)
        await delivery._advance(db, item, row, now, server_dispatcher=True)
        assert item.body["state"] == "waiting_executor" and "не подтвердил" in item.body["reason"]
        assert "deadline" not in item.body
        await delivery._advance(db, item, row, now + delivery.ACK, server_dispatcher=True)
        assert item.body["state"] == "waiting_executor"
        fresh = here(name, "claude")
        fresh.message_id = "reconnected"
        fresh.created_at = now + timedelta(seconds=30)
        db.add(fresh)
        listening(await db.scalar(select(Instance).where(Instance.label == name)), fresh.created_at)
        await db.flush()
        await delivery._advance(db, item, row, now + delivery.ACK, server_dispatcher=True)
        assert row.responsible == name and not row.lease_holder
        assert item.body["state"] == "sent" and item.body["verify_access"]
        assert item.body["unanswered"] == [] and "reason" not in item.body
