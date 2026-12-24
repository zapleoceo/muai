"""An archived or long silent executor is neither responsible for open cards nor asked to check them."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from dashboard.absent_responsible import ACTION, replace_absent
from dashboard.console.inbox import coordinator, selection
from dashboard.watchdog_blocked import dispatch_blocked
from office_pm_helpers import coordinator_on
from sqlalchemy import select
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.absence import presence_of
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_presence import ARCHIVED_KEY, KEY
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_events import record_event
from vera_shared.room.task_queue import next_task
from vera_shared.room.tasks import claim
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
PM = selection.PM
DAYS = timedelta(days=3)


async def _register(sqlite_db, session, principal="dot", silent=DAYS, **info):
    issued = await register_instance(principal=principal, session=session, label=session)
    async with sqlite_db() as db:
        row = await db.get(Instance, issued["instance_id"])
        row.last_seen_at = utc_naive_now() - silent
        row.client_info = {**row.client_info, **info}
    return issued


async def _card(sqlite_db, key="card", **fields):
    values = {"title": "Работа", "status": "open", "created_by": "claude", "project": "muai", "responsible": PM,
              "auto_pickup": True, "personal": False, **fields}
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id=key, **values))


async def _all_coordinators_gone(sqlite_db):
    for name in (PM, "Acer_Dispatcher"):
        await _register(sqlite_db, name)


async def _state(sqlite_db, key="card"):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        return {column.name: getattr(row, column.name) for column in RoomTaskRow.__table__.columns}


async def _messages(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))


async def test_automatic_card_returns_to_the_pool_and_is_issued(sqlite_db):
    await _register(sqlite_db, PM)
    await _card(sqlite_db)
    before = await _state(sqlite_db)
    assert await replace_absent() == ["card"]
    assert await _state(sqlite_db) == {**before, "responsible": SERVER_DISPATCHER}
    async with sqlite_db() as db:
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "card"))
        assert event.data == {"action": ACTION, "previous": PM, "responsible": SERVER_DISPATCHER}
    assert await replace_absent() == []
    taken = await next_task(room="main", agent="claude", project=None, lease_seconds=600, session="Dev", account=None)
    assert taken["task_id"] == "card" and taken["lease_holder"] == "claude"


async def test_live_lease_stays_and_its_holder_becomes_responsible(sqlite_db):
    await _register(sqlite_db, PM)
    await _card(sqlite_db)
    await claim(room="main", task_id="card", agent="claude", session="Dev", lease_seconds=3600)
    before = await _state(sqlite_db)
    assert await replace_absent() == ["card"]
    assert await _state(sqlite_db) == {**before, "responsible": "Dev"}


@pytest.mark.parametrize("wait", [
    {"waiting_until": utc_naive_now() + timedelta(days=2), "waiting_reason": "Замер"},
    {"waiting_decision_owner": "owner", "waiting_reason": "Решение владельца"},
    {"depends_on": ["other"], "status": "blocked"},
    {"refs": [{"kind": "pr", "ref": "zapleoceo/muai#1"}], "waiting_reason": "CI",
     "waiting_until": utc_naive_now() + timedelta(hours=1)},
])
async def test_a_real_wait_keeps_every_field_but_the_name(sqlite_db, wait):
    await _register(sqlite_db, PM)
    await _card(sqlite_db, **wait)
    before = await _state(sqlite_db)
    assert await replace_absent() == ["card"]
    assert await _state(sqlite_db) == {**before, "responsible": SERVER_DISPATCHER}
    assert await next_task(room="main", agent="claude", project=None, lease_seconds=600, session="Dev",
                           account=None) is None


async def test_the_timer_of_the_silent_session_is_left_to_its_own_return(sqlite_db):
    await _register(sqlite_db, "Dev", "claude")
    await _card(sqlite_db, responsible="Dev", holder_session="Dev", status="in_progress", auto_pickup=False,
                waiting_until=utc_naive_now() + timedelta(days=2), waiting_reason="Замер")
    assert await replace_absent() == []


async def test_manual_card_gets_a_coordinator_who_can_take_it(sqlite_db):
    await _all_coordinators_gone(sqlite_db)
    await _card(sqlite_db, auto_pickup=False)
    assert await replace_absent() == []  # nobody to name yet, and the card must not lose its last name
    dot = await _register(sqlite_db, "DOT", silent=timedelta(hours=2))
    assert await replace_absent() == ["card"]
    assert (await _state(sqlite_db))["responsible"] == "DOT"
    assert await next_task(room="main", agent="claude", project=None, lease_seconds=600, session="Dev",
                           account=None) is None
    taken = await next_task(room="main", agent="dot", project=None, lease_seconds=600, session="DOT", account=None,
                            instance=dot["instance"])
    assert taken["task_id"] == "card"


async def test_personal_owner_chosen_final_and_unknown_names_stay(sqlite_db):
    await _register(sqlite_db, PM)
    await _card(sqlite_db, "private", personal=True)
    await _card(sqlite_db, "done", status="done")
    await _card(sqlite_db, "person", responsible="Дмитрий")
    await _card(sqlite_db, "chosen")
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="chosen", kind="metadata_updated", agent="owner",
                           source_kind="human", data={"before": {"responsible": None}, "after": {"responsible": PM}})
    assert await replace_absent() == []


async def test_presence_counts_the_day_the_archive_and_unregistered_writers(sqlite_db):
    now = utc_naive_now()
    hour = timedelta(hours=1)
    mark = {"at": now.isoformat(), "reason": "superseded"}
    await _register(sqlite_db, "Day", silent=23 * hour)
    await _register(sqlite_db, "Old", silent=25 * hour)
    await _register(sqlite_db, "Shelved", silent=2 * hour, **{ARCHIVED_KEY: mark})
    await _register(sqlite_db, "Answered", silent=2 * hour, **{KEY: {"epoch": 1, "status": "archived"}})
    await _register(sqlite_db, "Quiet", silent=2 * hour, **{KEY: {"epoch": 1, "status": "offline"}})
    await _register(sqlite_db, "Writer")
    async with sqlite_db() as db:
        db.add(RoomMessageRow(room="main", message_id="m", from_agent="dot", from_session="Writer", body="b",
                              status="info", created_at=now - hour))
    async with sqlite_db() as db:
        found = await presence_of(db, ["Day", "Old", "Shelved", "Answered", "Quiet", "Writer", "Nobody"], now)
    assert found == {"Day": True, "Old": False, "Shelved": False, "Answered": False, "Quiet": True, "Writer": True}


async def test_the_watchdog_writes_to_the_present_stand_in_and_never_to_the_archive(sqlite_db):
    await _all_coordinators_gone(sqlite_db)
    await _register(sqlite_db, "Mail", "claude-duet", silent=timedelta(hours=3))
    past = utc_naive_now() - timedelta(hours=1)
    await _card(sqlite_db, "stuck", project="Vera", status="blocked", responsible=None, updated_at=past)
    assert await dispatch_blocked() == ["stuck"]
    assert await pm.reconcile_office(utc_naive_now() + timedelta(minutes=20)) == ["stuck"]
    messages = await _messages(sqlite_db)
    assert {(m.to_agent, m.body.split(",")[0]) for m in messages} == {("claude-duet", "claude-duet")}
    assert len(messages) == 2 and (await _state(sqlite_db, "stuck"))["responsible"] == "claude-duet"


async def test_nobody_is_written_to_until_a_coordinator_returns(sqlite_db):
    await _all_coordinators_gone(sqlite_db)
    past = utc_naive_now() - timedelta(hours=1)
    await _card(sqlite_db, "stuck", project="Vera", status="blocked", responsible=None, updated_at=past)
    now = utc_naive_now()
    async with sqlite_db() as db:
        assert await coordinator.choose(db, now, PM) == ("", False, "", "")
    assert await dispatch_blocked(now) == []
    assert await pm.reconcile_office(now) == ["stuck"]
    assert await pm.reconcile_office(now + timedelta(hours=3)) == []
    assert await _messages(sqlite_db) == []
    async with sqlite_db() as db:
        texts = list(await db.scalars(select(RoomTaskEventRow.text).where(RoomTaskEventRow.task_id == "stuck")))
    assert len(texts) == 1 and "Сообщение не отправлено" in texts[0]
    await coordinator_on(sqlite_db, now + timedelta(hours=4))
    assert await pm.reconcile_office(now + timedelta(hours=4)) == ["stuck"]
    assert [m.body.split(",")[0] for m in await _messages(sqlite_db)] == [PM]


async def test_a_new_card_without_an_executor_goes_to_the_pool_once_the_coordinator_is_gone(sqlite_db):
    assert (await selection.select_executor("Vera", "tech", "Работа"))[0] == PM
    await _register(sqlite_db, PM)
    assert (await selection.select_executor("Vera", "tech", "Работа"))[:2] == (SERVER_DISPATCHER, None)
