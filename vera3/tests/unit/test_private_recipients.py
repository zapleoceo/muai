"""Duet and DOT are asked first for personal and family cards, whichever account DOT works under."""
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_dot_subscription import subscribe
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _grant, _join, _offer
from test_pool_rules import _claim, _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.db.models_room_events import RoomEventOutboxRow
from vera_shared.inbox import jobs
from vera_shared.office import pm_lease_refusal
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import handoff, task_queue, tasks
from vera_shared.room.lease_check import resolve_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = "vera-inbox-7"


async def _next(joined, principal, session):
    return await task_queue.next_task(room="main", agent=principal, project=None, session=session, account=None,
                                      instance=joined["instance"], lease_seconds=120)


@pytest.mark.parametrize("project", ["personal", "family", "Личное", "Семья"])
@pytest.mark.parametrize("account", ["codex", "dot"])
async def test_dot_is_offered_a_private_card_and_takes_it(sqlite_db, project, account):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    dot = await _join(sqlite_db, account, "DOT")
    assert await _offer(sqlite_db, KEY, project) == ("DOT", "sent")
    assert await _next(fresh, "claude", "Fresh") is None
    held = await _claim(fresh, KEY)
    assert held["lease_holder"] == "claude"
    await tasks.release(room="main", task_id=KEY, agent="claude", fencing_token=held["fencing_token"],
                        instance=fresh["instance"], status="open")
    assert (await _next(dot, account, "DOT"))["task_id"] == KEY
    assert await _step(sqlite_db, utc_naive_now(), KEY) == ("DOT", "accepted")


async def test_name_in_the_request_does_not_make_a_session_dot(sqlite_db):
    dev = await _join(sqlite_db, "dot", "Dev", missing="consent")
    assert await _offer(sqlite_db, KEY, "personal") == (SERVER_DISPATCHER, "waiting_executor")
    async with sqlite_db() as db:
        reason = (await db.get(Item, (jobs.DELIVERY, KEY))).body["reason"]
        assert "на связи нет сессии" in reason and "доступ" not in reason and "допуск" not in reason
        row = await db.get(RoomTaskRow, ("main", KEY))
        for identity in (None, await resolve_instance(db, "dot", dev["instance"])):
            assert await pm_lease_refusal.refusal(db, row, utc_naive_now(), "dot", "DOT", identity) is None


@pytest.mark.parametrize(("account", "session"), [("dot", "DOT"), ("claude-duet", "Duet")])
async def test_private_dot_webhook_wakes_account_without_making_it_ready(sqlite_db, account, session):
    now = utc_naive_now()
    await subscribe("dot-wake-fixture", now + timedelta(days=1))
    dev = await _join(sqlite_db, "dot", "Dev", missing="consent")  # it takes cards itself, the pool does not ask it
    assert await _offer(sqlite_db, KEY, "personal") == (SERVER_DISPATCHER, "waiting_executor")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY))
        assert not row.lease_holder
        message, = await db.scalars(select(RoomMessageRow))
        wake, = await db.scalars(select(RoomEventOutboxRow))
        assert (message.to_agent, message.task_id, wake.task_id) == ("dot", None, "")
        assert KEY not in wake.body and message.body not in wake.body
        assert "на связи нет сессии" not in (await db.get(Item, (jobs.DELIVERY, KEY))).body["reason"]
        wake.status = "delivered"  # A webhook receipt still does not prove a current Room listener.

    assert await _step(sqlite_db, now + timedelta(seconds=30), KEY) == (SERVER_DISPATCHER, "waiting_executor")
    held = await _next(dev, "dot", "Dev")
    assert held["lease_holder"] == "dot"
    await tasks.release(room="main", task_id=KEY, agent="dot", fencing_token=held["fencing_token"],
                        instance=dev["instance"], status="open")
    assert await _step(sqlite_db, now + timedelta(seconds=90), KEY) == (SERVER_DISPATCHER, "waiting_executor")
    async with sqlite_db() as db:
        assert len(list(await db.scalars(select(RoomEventOutboxRow)))) == 1
        assert "на связи нет сессии" in (await db.get(Item, (jobs.DELIVERY, KEY))).body["reason"]

    keeper = await _join(sqlite_db, account, session)
    assert await _step(sqlite_db, now + timedelta(seconds=91), KEY) == (session, "sent")
    assert (await _next(keeper, account, session))["task_id"] == KEY


async def test_handoff_of_a_private_card_reaches_an_ordinary_executor(sqlite_db):
    duet = await _join(sqlite_db, "claude-duet", "Duet")
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await add(sqlite_db, _private_card())
    held = await _claim(duet, KEY, "claude-duet", "Duet")
    give = {"room": "main", "task_id": KEY, "agent": "claude-duet", "fencing_token": held["fencing_token"],
            "instance": duet["instance"]}
    await handoff.offer(**give, to_agent="claude")
    taken = await handoff.accept(room="main", task_id=KEY, agent="claude", session="Fresh", instance=fresh["instance"])
    assert taken["lease_holder"] == "claude"


def _private_card():
    row = task(KEY)
    row.project, row.responsible = "personal", SERVER_DISPATCHER
    return row


@pytest.mark.parametrize(("project", "account", "name"), [("family", "dot", "DOT"), ("Veranda", "claude", "Fresh")])
async def test_card_that_already_waits_is_offered_on_the_next_pass(sqlite_db, project, account, name):
    row, now = task(KEY), utc_naive_now()
    row.project, row.responsible = project, SERVER_DISPATCHER
    await add(sqlite_db, row, _grant(project.casefold(), "claude-duet"), Item(kind=jobs.DELIVERY, id=KEY, body={
        "id": KEY, "room": "main", "task": KEY, "state": "waiting_executor", "target": SERVER_DISPATCHER,
        "at": jobs.stamp(now), "due": jobs.stamp(now), "reason": "Нужен исполнитель с допуском.",
        "verify_access": True}))
    assert await _step(sqlite_db, now, KEY) == (SERVER_DISPATCHER, "waiting_executor")
    await _join(sqlite_db, account, name)
    assert await _step(sqlite_db, utc_naive_now(), KEY) == (name, "sent")
    async with sqlite_db() as db:
        body = (await db.get(Item, (jobs.DELIVERY, KEY))).body
        assert body["recipient"] == account and "verify_access" not in body and "reason" not in body
