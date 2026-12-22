"""An unanswered session is asked less and less often, then not at all until it shows up."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import delivery, jobs, pickup_backoff, selection
from office_pm_helpers import listen, listening
from sqlalchemy import select
from test_inbox_delivery_recovery import event, task
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_pm_complexity import SONNET
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
NAME, KEY = "Solo", "quiet"
SECOND = timedelta(seconds=1)


async def _setup(sqlite_db, project="Vera"):
    await register_instance(principal="claude", label=NAME, session=NAME, client_info={"executor_model": SONNET})
    row = task(KEY)
    row.project, row.responsible = project, SERVER_DISPATCHER
    await add(sqlite_db, row, Grant(room="main", project=project.casefold(), principals=["claude"], version=1,
                                    changed_by="owner", reason="synthetic"))


async def _load(db, now):
    row = await db.get(RoomTaskRow, ("main", KEY))
    item = Item(kind=jobs.DELIVERY, id=KEY, body={
        "id": KEY, "room": "main", "task": KEY, "state": "queued", "at": jobs.stamp(now)})
    db.add(item)
    return item, row


async def _step(db, item, row, at):
    """The session keeps polling, but never takes the card."""
    inst = await db.scalar(select(Instance).where(Instance.label == NAME))
    listening(inst, at)
    inst.last_seen_at = at
    await db.flush()
    await delivery._advance(db, item, row, at, server_dispatcher=True)
    return item.body["state"]


async def _exhaust(db, item, row, at):
    """Three requests with pauses of 2 and 10 minutes. Returns the time of the third miss."""
    assert await _step(db, item, row, at) == "sent" and row.responsible == NAME
    for pause in pickup_backoff.PAUSES[:-1]:
        at += delivery.ACK
        assert await _step(db, item, row, at) == "waiting_executor" and row.responsible == SERVER_DISPATCHER
        assert pickup_backoff.EXHAUSTED not in item.body
        assert await _step(db, item, row, at + pause - SECOND) == "waiting_executor"
        at += pause
        assert await _step(db, item, row, at) == "sent"
    at += delivery.ACK
    assert await _step(db, item, row, at) == "waiting_executor"
    assert item.body[pickup_backoff.EXHAUSTED] == [NAME]
    return at


async def test_messages_without_listening_do_not_open_a_granted_route(sqlite_db):
    await _setup(sqlite_db)
    await add(sqlite_db, here(NAME, "claude"))
    for expected in ([], [NAME]):
        async with sqlite_db() as db:
            routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", access_required=True)
            assert list(routes) == expected
        await listen(sqlite_db, NAME)


@pytest.mark.parametrize("project", ["Vera", "personal"])
async def test_exhausted_card_has_one_reason_and_one_escalation(sqlite_db, project):
    await _setup(sqlite_db, project)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now)
        for minutes in (1, 31, 120):
            assert await _step(db, item, row, at + timedelta(minutes=minutes)) == "waiting_executor"
        assert item.body["reason"].startswith("Три запроса") and NAME in item.body["reason"]
        assert row.responsible == SERVER_DISPATCHER and not row.lease_holder
        messages = list(await db.scalars(select(RoomMessageRow)))
        assert sum(m.to_agent == "claude" for m in messages) == 3
        alerts = [m for m in messages if m.to_agent != "claude"]
        # The coordinator's shared account must not receive a private card.
        assert len(alerts) == (project == "Vera")
        assert all(m.to_agent == "dot" and m.body.startswith(selection.PM) for m in alerts)
        events = await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == KEY))
        assert sum((e.text or "").startswith("Три запроса") for e in events) == 1


async def test_new_registration_lifts_the_exclusion(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now)
        inst = await db.scalar(select(Instance).where(Instance.label == NAME))
        inst.epoch += 1
        at += pickup_backoff.PAUSES[0]
        assert await _step(db, item, row, at) == "sent" and pickup_backoff.EXHAUSTED not in item.body
        assert await _step(db, item, row, at + delivery.ACK) == "waiting_executor"
        assert item.body[pickup_backoff.MISSES][NAME]["count"] == 1


async def test_claim_of_any_card_lifts_the_exclusion_after_the_pause(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now)
        db.add(event("other", "claimed", agent="claude", session=NAME, at=at + SECOND))
        resume = at + pickup_backoff.PAUSES[-1]
        assert await _step(db, item, row, resume - SECOND) == "waiting_executor"
        assert await _step(db, item, row, resume) == "sent"


async def test_manual_assignment_is_slowed_but_never_excluded(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY))
        at, details = utc_naive_now(), {}
        for pause in (*pickup_backoff.PAUSES, pickup_backoff.PAUSES[-1]):
            state = await pickup_backoff.assess(db, row, details, {NAME: at}, at, manual=True)
            assert NAME in state.blocked and not state.exhausted
            details = {pickup_backoff.MISSES: state.misses}
            at += pause
            assert not (await pickup_backoff.assess(db, row, details, {}, at, manual=True)).blocked
            at += delivery.ACK
