"""A check that nobody can answer ends in one visible reason, not in repeated messages."""
from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from dashboard.console.queue_view import board_view
from dashboard.watchdog_blocked import dispatch_blocked
from office_pm_helpers import coordinator_on, listening
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import coordinator, selection
from vera_shared.office.dispatcher_names import LEGACY_DISPATCHER, SERVER_DISPATCHER
from vera_shared.room import task_progress, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = "stopped"
HOUR = timedelta(hours=1)


async def _blocked(sqlite_db, project=None):
    await tasks.claim(room="main", task_id=KEY, agent="claude", lease_seconds=600)
    await task_progress.set_state(room="main", task_id=KEY, agent="claude", fencing_token=1,
                                  state="blocked", reason="synthetic detail")
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", KEY))).project = project


async def _journal(sqlite_db):
    async with sqlite_db() as db:
        messages = list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))
        checks = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "watchdog_action").order_by(RoomTaskEventRow.id)))
        return messages, checks


async def _reason(now):
    return next(card for card in (await board_view(now)).items if card.task_id == KEY).attention_reason


async def test_absent_coordinator_gets_no_repeats_until_it_listens(sqlite_db):
    await _blocked(sqlite_db)
    now = utc_naive_now() + timedelta(minutes=3)
    assert await dispatch_blocked(now) == [KEY]
    assert await pm.reconcile_office(now + timedelta(minutes=16)) == [KEY]
    for hours in (1, 3, 8, 24):
        assert not await pm.reconcile_office(now + hours * HOUR)
    messages, checks = await _journal(sqlite_db)
    assert len(messages) == len(checks) == 2
    reason = await _reason(now + 24 * HOUR)
    assert "synthetic detail" in reason and "Координатор не на связи" in reason
    await coordinator_on(sqlite_db, now + 25 * HOUR)
    assert await pm.reconcile_office(now + 25 * HOUR) == [KEY]
    messages, _ = await _journal(sqlite_db)
    assert len(messages) == 3 and messages[-1].body.startswith(selection.PM)
    assert "Координатор не на связи" not in await _reason(now + 25 * HOUR)


async def test_private_block_ends_in_one_waiting_state(sqlite_db):
    await _blocked(sqlite_db, "personal")
    now = utc_naive_now() + timedelta(minutes=3)
    await coordinator_on(sqlite_db, now)
    assert await dispatch_blocked(now) == [KEY]
    for hours in (1, 5, 24):
        await coordinator_on(sqlite_db, now + hours * HOUR)
        assert not await dispatch_blocked(now + hours * HOUR)
        assert not await pm.reconcile_office(now + hours * HOUR)
    messages, checks = await _journal(sqlite_db)
    assert not messages and len(checks) == 1
    assert checks[0].text.startswith("Личная карточка") and "synthetic detail" not in checks[0].text
    assert "Личная карточка заблокирована" in await _reason(now + 24 * HOUR)


async def test_expired_private_wait_is_not_rechecked_forever(sqlite_db):
    now = utc_naive_now()
    row = task(KEY, status="blocked", waiting_until=now - HOUR, waiting_reason="synthetic detail",
               next_checkpoint_at=now - timedelta(minutes=1))
    row.project, row.auto_pickup = "family", False
    await add(sqlite_db, row)
    assert await pm.reconcile_office(now) == [KEY]
    for minutes in (16, 32, 300):
        assert not await pm.reconcile_office(now + timedelta(minutes=minutes))
    messages, checks = await _journal(sqlite_db)
    assert not messages and len(checks) == 1 and checks[0].data["parked"] == "private"
    async with sqlite_db() as db:
        current = await db.get(RoomTaskRow, ("main", KEY))
        assert current.status == "blocked" and current.next_checkpoint_at is None
        assert current.responsible == "Acer_Inbox" and not current.lease_holder


async def test_listening_coordinator_is_chosen_by_name_and_presence(sqlite_db):
    now = utc_naive_now()

    async def choose(first):
        async with sqlite_db() as db:
            return (await coordinator.choose(db, now, first))[:2]

    assert await choose(selection.PM) == (selection.PM, False)
    # The queue name is never an addressee.
    assert await choose(SERVER_DISPATCHER) == (selection.PM, False)
    await coordinator_on(sqlite_db, now, LEGACY_DISPATCHER)
    assert await choose(selection.PM) == (LEGACY_DISPATCHER, True)
    await coordinator_on(sqlite_db, now)
    assert await choose(selection.PM) == (selection.PM, True)
    await coordinator_on(sqlite_db, now - timedelta(minutes=10))
    assert await choose(selection.PM) == (LEGACY_DISPATCHER, True)


async def test_listening_duet_answers_for_an_absent_coordinator(sqlite_db):
    await _blocked(sqlite_db)
    now = utc_naive_now() + timedelta(minutes=3)
    await register_instance(principal="claude-duet", label="duet-session", session="duet-session",
                            client_info={"executor_model": "claude-opus-5-6"})
    async with sqlite_db() as db:
        inst = await db.scalar(select(Instance).where(Instance.label == "duet-session"))
        listening(inst, now, pool=True).last_seen_at = now
    assert await dispatch_blocked(now) == [KEY]
    messages, _ = await _journal(sqlite_db)
    assert [m.to_agent for m in messages] == ["claude-duet"] and messages[0].body.startswith("duet-session")
    async with sqlite_db() as db:
        # A stand-in answers the reminder. The card does not become its assignment.
        assert (await db.get(RoomTaskRow, ("main", KEY))).responsible == LEGACY_DISPATCHER
    await coordinator_on(sqlite_db, now)
    async with sqlite_db() as db:
        assert (await coordinator.choose(db, now, selection.PM)).recipient == "dot"


async def test_listening_alone_does_not_make_a_session_the_pm(sqlite_db):
    """A session of the Duet account polls Room for its own task and never offered itself for shared work."""
    await _blocked(sqlite_db)
    now = utc_naive_now() + timedelta(minutes=3)
    await register_instance(principal="claude-duet", label="disk-copy", session="disk-copy",
                            client_info={"executor_model": "claude-opus-5-6"})
    async with sqlite_db() as db:
        inst = await db.scalar(select(Instance).where(Instance.label == "disk-copy"))
        listening(inst, now).last_seen_at = now
    assert await dispatch_blocked(now) == [KEY]
    later = now + timedelta(minutes=16)
    async with sqlite_db() as db:
        listening(await db.scalar(select(Instance).where(Instance.label == "disk-copy")), later).last_seen_at = later
    assert await pm.reconcile_office(later) == [KEY]
    messages, _ = await _journal(sqlite_db)
    assert messages and all(m.to_agent == "dot" and "disk-copy" not in m.body for m in messages)
    assert "Координатор не на связи" in await _reason(later)


async def test_dot_stands_in_without_an_offer_for_shared_work(sqlite_db):
    now = utc_naive_now()
    await register_instance(principal="dot", label="DOT", session="DOT",
                            client_info={"executor_model": "claude-opus-5-6"})
    async with sqlite_db() as db:
        listening(await db.scalar(select(Instance).where(Instance.label == "DOT")), now).last_seen_at = now
    async with sqlite_db() as db:
        pick = await coordinator.choose(db, now, selection.PM)
    assert (pick.name, pick.live, pick.recipient) == ("DOT", True, "dot")
