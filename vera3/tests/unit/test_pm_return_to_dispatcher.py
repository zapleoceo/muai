"""An unaccepted PM assignment leaves the executor's desk but keeps its access policy."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm
from office_pm_helpers import listening, pm_turn, quota, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_pm_access_delivery import _grant
from test_pm_complexity import SONNET, _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import (
    delivery,
    delivery_issue,
    pickup_backoff,
    selection,
)
from vera_shared.office import pm_lease_refusal, pm_owner_choice
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _issued(sqlite_db, monkeypatch):
    subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "dot"), _profile("Acer_Panel", SONNET), here("Acer_Panel"))
    await add(sqlite_db, quota("Acer_Panel"))
    key = await office_pm.enqueue(task_id="late-pm", title="Пульт", goal="Добавить поле",
                                  project="Vera", trusted=True)
    await pm_turn()
    now = utc_naive_now()
    ticket = Item(kind=jobs.DELIVERY, id=key, body={
        "room": "main", "task": key, "state": "sent", "target": "Acer_Panel", "recipient": "dot",
        "at": jobs.stamp(now), "sent_at": jobs.stamp(now), "attempt": 3,
        "deadline": jobs.stamp(now + delivery_issue.ACK),
    })
    await add(sqlite_db, ticket)
    return key, now + delivery_issue.ACK


async def _read(db, at):
    """The session polls Room and gets the request, but does not take the card."""
    listening(await db.get(Instance, "Acer_Panel"), at)
    await db.flush()


@pytest.mark.parametrize("manual", [False, True])
async def test_pm_request_waits_for_the_next_visit(sqlite_db, monkeypatch, manual):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    until = deadline - delivery_issue.ACK + pickup_backoff.UNREAD
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        if manual:
            await record_event(db, room="main", task_id=key, kind="metadata_updated", agent="owner",
                               source_kind="human", data={"before": {"responsible": "Other"},
                                                          "after": {"responsible": "Acer_Panel"}})
            await db.flush()
        for at in (deadline, until - timedelta(seconds=1)):
            await delivery._advance(db, ticket, task, at)
            assert task.responsible == "Acer_Panel" and ticket.body["state"] == "sent"
            assert ticket.body["wait_until"] == jobs.stamp(until) and task.next_checkpoint_at == until
            assert not ticket.body.get(pickup_backoff.MISSES)
        requests = select(Message.message_id).where(Message.task_id == key, Message.status == "request")
        assert len(list(await db.scalars(requests))) == 1
        await delivery._advance(db, ticket, task, until)
        assert ticket.body["state"] == "waiting_model"
        assert task.responsible == ("Acer_Panel" if manual else PM_WAITING_ASSIGNEE)


@pytest.mark.parametrize("state", ["sent", "waiting_model"])
async def test_pm_timeout_returns_once_and_next_candidate_gets_new_request(sqlite_db, monkeypatch, state):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        task.next_checkpoint_at = deadline
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        pm = await db.get(Item, (office_pm.KIND, key))
        original = dict(pm.body)
        assert original["department_owner"] == "pm"
        ticket.body = {**ticket.body, "state": state}
        await _read(db, deadline - timedelta(seconds=30))
        for dt in (0, 15):
            await delivery._advance(db, ticket, task, deadline + timedelta(seconds=dt))
            assert task.responsible == ticket.body["target"] == pm.body["responsible"] == PM_WAITING_ASSIGNEE
            assert not task.lease_holder and not task.next_checkpoint_at
            assert not pm.body["executor_principal"] and not pm.body["executor_model"]
            assert pm.body["department_owner"] == "pm"
            assert ticket.body["state"] == "waiting_model" and ticket.body["unanswered"] == ["Acer_Panel"]
            assert not {"recipient", "sent_at", "deadline"}.intersection(ticket.body)
            assert ticket.body["due"] == jobs.stamp(deadline + timedelta(seconds=dt + 15))
        events = await db.scalars(select(Event).where(Event.task_id == key, Event.kind == "metadata_updated"))
        assert sum((e.data or {}).get("delivery") == "waiting_model" for e in events) == 1
        db.add_all([_profile("Acer_Vera", SONNET), here("Acer_Vera"), quota("Acer_Vera")])
        await db.flush()
        now = deadline + timedelta(seconds=30)
        waiting = pm.body
        for legacy in (PM_WAITING_ASSIGNEE, SERVER_DISPATCHER, None):
            task.responsible = legacy
            if legacy is None:
                pm.body = {**waiting, "executor_principal": "dot",
                           "executor_instance": "Acer_Panel", "executor_epoch": 1}
            assert not await offers_repo.can_receive_offer(db, task, now, "dot")
            assert await pm_lease_refusal.refusal(
                db, task, now, "dot", "Acer_Vera", None) == pm_owner_choice.PM_WAITING_PICK
            assert await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Vera", None, explicit=True) is None
        pm.body = waiting
        task.responsible = PM_WAITING_ASSIGNEE
        await delivery._advance(db, ticket, task, now)
        assert task.responsible == ticket.body["target"] == pm.body["responsible"] == "Acer_Vera"
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        assert ticket.body["recipient"] == pm.body["executor_principal"] == "dot"
        assert (pm.body["executor_instance"], pm.body["executor_epoch"]) == ("Acer_Vera", 1)
        correct = LeaseIdentity("Acer_Vera", 1)
        assert await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Vera", correct) is None
        for wrong in (LeaseIdentity("Acer_Vera", 2), LeaseIdentity("Acer_Panel", 1)):
            assert await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Vera", wrong)
        # Another session names the card itself: the choice of PM does not stop it.
        db.add_all([_profile("Acer_Other", SONNET), here("Acer_Other")])
        await db.flush()
        other = LeaseIdentity("Acer_Other", 1)
        assert "другому экземпляру" in await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Other", other)
        assert await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Other", other, explicit=True) is None
        bound = pm.body
        pm.body = {key: value for key, value in bound.items() if key not in {"executor_instance", "executor_epoch"}}
        assert await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Vera", correct) is None
        assert await pm_lease_refusal.refusal(db, task, now, "dot", "Acer_Panel", LeaseIdentity("Acer_Panel", 1))
        pm.body = bound
        assert task.next_checkpoint_at == now + delivery_issue.ACK
        for field in ("brief", "models", "qa_required", "access_required", "project", "department_owner"):
            assert pm.body[field] == original[field]
        requests = await db.scalars(select(Message).where(Message.task_id == key, Message.status == "request"))
        assert len(list(requests)) == 2


async def test_pm_does_not_offer_to_a_generation_that_resumed_after_ranking(sqlite_db, monkeypatch):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    find = selection.pm_routes

    async def reconnect_after_ranking(db, *args, **kwargs):
        routes = await find(db, *args, **kwargs)
        if "Acer_Vera" in routes:
            inst = await db.get(Instance, "Acer_Vera")
            inst.epoch = routes["Acer_Vera"].epoch + 1
            await db.flush()
        return routes

    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        await _read(db, deadline - timedelta(seconds=30))
        await delivery._advance(db, ticket, task, deadline)
        db.add_all([_profile("Acer_Vera", SONNET), here("Acer_Vera"), quota("Acer_Vera")])
        await db.flush()
        monkeypatch.setattr(selection, "pm_routes", reconnect_after_ranking)
        await delivery._advance(db, ticket, task, deadline + timedelta(seconds=15))
        pm = await db.get(Item, (office_pm.KIND, key))
        assert task.responsible == pm.body["responsible"] == PM_WAITING_ASSIGNEE
        assert pm.body["executor_instance"] is None and pm.body["executor_epoch"] is None
        assert ticket.body["state"] == "waiting_model"


async def test_pm_reconnect_keeps_the_original_request_before_ack_deadline(sqlite_db, monkeypatch):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    sent_at = deadline - delivery_issue.ACK
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        task.next_checkpoint_at = deadline
        original = dict(ticket.body)
        requests = select(Message.message_id).where(Message.task_id == key, Message.status == "request")
        initial = list(await db.scalars(requests))
        assert len(initial) == 1
        presence = await db.scalar(select(Message).where(Message.message_id == "here-Acer_Panel"))
        assert presence is not None
        await db.delete(presence)
        await db.flush()

        await delivery._advance(db, ticket, task, sent_at + delivery_issue.CHECK)
        assert task.responsible == "Acer_Panel"
        assert task.next_checkpoint_at == deadline
        for field in ("state", "target", "deadline", "sent_at", "recipient", "attempt"):
            assert ticket.body[field] == original[field]
        assert ticket.body["due"] == jobs.stamp(sent_at + 2 * delivery_issue.CHECK)

        next_check = sent_at + delivery_issue.CHECK + timedelta(seconds=15)
        assert next_check < deadline
        restored = here("Acer_Panel")
        restored.message_id += "-returned"
        restored.created_at = next_check - timedelta(seconds=1)
        db.add(restored)
        await db.flush()
        await delivery._advance(db, ticket, task, next_check)
        assert list(await db.scalars(requests)) == initial
        assert ticket.body["deadline"] == original["deadline"]
        assert not task.lease_holder
        await _read(db, deadline - timedelta(seconds=30))
        await delivery._advance(db, ticket, task, deadline)
        assert task.responsible == PM_WAITING_ASSIGNEE
        assert ticket.body["unanswered"] == ["Acer_Panel"]


async def test_pm_explicit_assignment_remains_in_place(sqlite_db, monkeypatch):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        pm = await db.get(Item, (office_pm.KIND, key))
        await record_event(db, room="main", task_id=key, kind="metadata_updated", agent="owner", source_kind="human",
                           data={"before": {"responsible": "Other"}, "after": {"responsible": "Acer_Panel"}})
        db.add_all([_profile("Acer_Vera", SONNET), here("Acer_Vera"), quota("Acer_Vera")])
        await _read(db, deadline - timedelta(seconds=30))
        await delivery._advance(db, ticket, task, deadline)
        assert task.responsible == ticket.body["target"] == pm.body["responsible"] == "Acer_Panel"
        assert ticket.body["state"] == "waiting_model"
        assert "владельцем" in ticket.body["reason"]


@pytest.mark.parametrize("previous", ["Acer_Panel", SERVER_DISPATCHER, PM_WAITING_ASSIGNEE])
async def test_new_manual_assignment_is_not_delayed_by_old_misses(sqlite_db, monkeypatch, previous):
    key, _ = await _issued(sqlite_db, monkeypatch)
    old = jobs.stamp(utc_naive_now() - timedelta(minutes=1))
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        pm = await db.get(Item, (office_pm.KIND, key))
        pm.body = {**pm.body, "responsible": previous}
        ticket.body = {**ticket.body, "deadline": old, "unanswered": ["Acer_Panel"],
                       "unanswered_at": {"Acer_Panel": old},
                       pickup_backoff.MISSES: {"Acer_Panel": {"count": 3, "at": old, "binding": None}}}
        await record_event(db, room="main", task_id=key, kind="metadata_updated", agent="owner", source_kind="human",
                           data={"before": {"responsible": "Other"}, "after": {"responsible": "Acer_Panel"}})
        await db.flush()
        now = utc_naive_now()
        await delivery._advance(db, ticket, task, now)
        assert task.responsible == ticket.body["target"] == "Acer_Panel"
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        assert ticket.body["deadline"] == jobs.stamp(now + delivery_issue.ACK)
        assert not ticket.body["unanswered"] and not ticket.body[pickup_backoff.MISSES]
        requests = await db.scalars(select(Message).where(Message.task_id == key, Message.status == "request"))
        assert len(list(requests)) == 2
        # Only misses before the choice are forgotten.
        await _read(db, now + timedelta(seconds=30))
        await delivery._advance(db, ticket, task, now + delivery_issue.ACK)
        assert ticket.body["state"] == "waiting_model"
        assert ticket.body[pickup_backoff.MISSES]["Acer_Panel"]["count"] == 1
