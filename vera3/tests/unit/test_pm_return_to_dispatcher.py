"""An unaccepted PM assignment leaves the executor's desk but keeps its access policy."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm
from dashboard.console.inbox import delivery, jobs
from office_pm_helpers import subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_pm_access_delivery import _grant
from test_pm_complexity import SONNET, _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _issued(sqlite_db, monkeypatch):
    subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "dot"), _profile("Acer_Panel", SONNET), here("Acer_Panel"))
    key = await office_pm.enqueue(task_id="late-pm", title="Пульт", goal="Добавить поле",
                                  project="Vera", trusted=True)
    assert await office_pm.tick()
    now = utc_naive_now()
    ticket = Item(kind=jobs.DELIVERY, id=key, body={
        "room": "main", "task": key, "state": "sent", "target": "Acer_Panel", "recipient": "dot",
        "at": jobs.stamp(now), "sent_at": jobs.stamp(now), "attempt": 3,
        "deadline": jobs.stamp(now + delivery.ACK),
    })
    await add(sqlite_db, ticket)
    return key, now + delivery.ACK


@pytest.mark.parametrize("state", ["sent", "waiting_model"])
async def test_pm_timeout_returns_once_and_next_candidate_gets_new_request(sqlite_db, monkeypatch, state):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        task.next_checkpoint_at = deadline
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        pm = await db.get(Item, (office_pm.KIND, key))
        original = dict(pm.body)
        ticket.body = {**ticket.body, "state": state}
        for dt in (0, 15):
            await delivery._advance(db, ticket, task, deadline + timedelta(seconds=dt))
            assert task.responsible == ticket.body["target"] == pm.body["responsible"] == SERVER_DISPATCHER
            assert not task.lease_holder and not task.next_checkpoint_at
            assert not pm.body["executor_principal"] and not pm.body["executor_model"]
            assert ticket.body["state"] == "waiting_model" and ticket.body["unanswered"] == ["Acer_Panel"]
            assert not {"recipient", "sent_at", "deadline"}.intersection(ticket.body)
            assert ticket.body["due"] == jobs.stamp(deadline + timedelta(seconds=dt + 15))
        events = await db.scalars(select(Event).where(Event.task_id == key, Event.kind == "metadata_updated"))
        assert sum((e.data or {}).get("delivery") == "waiting_model" for e in events) == 1
        db.add_all([_profile("Acer_Vera", SONNET), here("Acer_Vera")])
        await db.flush()
        await delivery._advance(db, ticket, task, deadline + timedelta(seconds=30))
        assert task.responsible == ticket.body["target"] == pm.body["responsible"] == "Acer_Vera"
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        assert ticket.body["recipient"] == pm.body["executor_principal"] == "dot"
        assert task.next_checkpoint_at == deadline + timedelta(seconds=30) + delivery.ACK
        for field in ("brief", "models", "qa_required", "access_required", "project"):
            assert pm.body[field] == original[field]
        requests = await db.scalars(select(Message).where(Message.task_id == key, Message.status == "request"))
        assert len(list(requests)) == 2


async def test_pm_explicit_assignment_remains_in_place(sqlite_db, monkeypatch):
    key, deadline = await _issued(sqlite_db, monkeypatch)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        ticket = await db.get(Item, (jobs.DELIVERY, key))
        pm = await db.get(Item, (office_pm.KIND, key))
        await record_event(db, room="main", task_id=key, kind="metadata_updated", agent="owner", source_kind="human",
                           data={"before": {"responsible": "Other"}, "after": {"responsible": "Acer_Panel"}})
        db.add_all([_profile("Acer_Vera", SONNET), here("Acer_Vera")])
        await db.flush()
        await delivery._advance(db, ticket, task, deadline)
        assert task.responsible == ticket.body["target"] == pm.body["responsible"] == "Acer_Panel"
        assert ticket.body["state"] == "waiting_model"
        assert "владельцем" in ticket.body["reason"]
