"""Timed return, live routing and acceptance are three different transitions."""
from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from test_office_silent_listener import _register
from test_room_passport_poll import ctx
from vera_mcp.room_inbox_wait import room_inbox_wait
from vera_mcp.room_task_tools import room_task_next
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.delivery import delivery
from vera_shared.office.pm_recovery import _scheduled_return
from vera_shared.room import task_queue, task_wait, tasks
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("mode", ["timer", "manual", "dependency", "fence"])
@pytest.mark.parametrize("expired_holder", [False, True])
async def test_deadline(sqlite_db, mode, expired_holder):
    with writing_as(AGENT):
        await tasks.open_task(room="main", task_id="timer", agent="claude", title="Review", paths=[],
                              project="Vera", auto_pickup=False if mode == "manual" else None)
        await tasks.claim(room="main", task_id="timer", agent="dot", session="Review", lease_seconds=600)
        await task_wait.wait(room="main", task_id="timer", agent="dot", fencing_token=1,
                             until_seconds=120, reason="collect metrics")
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "timer"))
        due = row.waiting_until
        row.responsible = "Review"
        if expired_holder:
            row.lease_until = due - timedelta(seconds=1)
        else:
            row.lease_holder = row.lease_until = None
        row.next_checkpoint_at = due + timedelta(hours=3)
        if mode == "dependency":
            row.depends_on = ["unfinished"]
        if mode == "fence":
            row.fencing_token += 1
        await db.commit()
    assert not await pm.reconcile_office(due - timedelta(seconds=1))
    assert await pm.reconcile_office(due) == ["timer"]
    assert not await pm.reconcile_office(due)
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "timer"))
        assert bool(row.waiting_until) == (mode == "dependency")
        assert row.auto_pickup == (mode == "timer")
    result = await task_queue.next_task(room="main", agent="dot", project=None, session="Dev",
                                        account=None, lease_seconds=600)
    assert bool(result) == (mode == "timer")


@pytest.mark.parametrize("project", ["academy", "personal", "family"])
async def test_dispatch_to_live_session(sqlite_db, monkeypatch, project):
    # Exercise dispatcher delivery when Academy rolls back from self-pickup.
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    name = "Dev_Terra"
    with writing_as(AGENT):
        handle = await _register(monkeypatch, session=name)
        await room_inbox_wait(ctx(), instance=handle, session=name, timeout_s=1, pool=True)
        now = utc_naive_now()
        async with sqlite_db() as db:
            task = Task(room="main", task_id="work", title="Build", project=project, auto_pickup=True,
                        created_by="claude", responsible="Server_Dispatcher")
            item = Item(kind="inbox_delivery", id="1", body={"state": "waiting_executor", "room": "main",
                                                            "task": "work", "at": now.isoformat()})
            db.add_all([task, item])
            await db.flush()
            await delivery._advance(db, item, task, now, server_dispatcher=True)
            assert not task.lease_holder
            if project == "academy":
                assert item.body["state"] == "sent" and task.responsible == name
            else:
                assert item.body["state"] == "waiting_executor"
            await db.commit()
        await room_task_next(ctx(), instance=handle, session=name)
        async with sqlite_db() as db:
            task = await db.get(Task, ("main", "work"))
            assert task.holder_session == name and task.lease_holder
            if project == "academy":
                item = await db.get(Item, ("inbox_delivery", "1"))
                await delivery._advance(db, item, task, utc_naive_now(), server_dispatcher=True)
                assert item.body["state"] == "accepted"


async def test_renewal_after_the_wait_cancels_the_timed_return(sqlite_db):
    held = {"room": "main", "task_id": "timer", "agent": "dot", "fencing_token": 1}
    with writing_as(AGENT):
        await tasks.open_task(room="main", task_id="timer", agent="claude", title="Review",
                              paths=[], project="Vera")
        await tasks.claim(room="main", task_id="timer", agent="dot", session="Review",
                          lease_seconds=600)
        await task_wait.wait(**held, until_seconds=120, reason="collect metrics")
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "timer"))
        row.responsible = "Review"
        due = row.waiting_until
        assert not await _scheduled_return(db, row, due)
        row.lease_until = None
        assert not await _scheduled_return(db, row, due)
        row.lease_holder = None
        assert await _scheduled_return(db, row, due)
        row.holder_seen_at = utc_naive_now() + timedelta(seconds=1)
        assert not await _scheduled_return(db, row, due)
