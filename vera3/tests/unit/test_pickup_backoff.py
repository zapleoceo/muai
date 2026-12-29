"""An unanswered session is asked less and less often, then not at all until it shows up."""
from datetime import timedelta

import pytest
from dashboard.console.queue_view import board_view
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
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import (
    delivery,
    delivery_hold,
    delivery_issue,
    pickup_backoff,
    selection,
)
from vera_shared.office import pm_presence
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.routing.project_key import access_key
from vera_shared.room import queue_addressing, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
NAME, KEY = "Solo", "quiet"
SECOND = timedelta(seconds=1)


async def _setup(sqlite_db, project="Vera", principal="claude", name=NAME):
    joined = await register_instance(principal=principal, label=name, session=name,
                                     client_info={"executor_model": SONNET})
    row = task(KEY)
    row.project, row.responsible = project, SERVER_DISPATCHER
    await add(sqlite_db, row, Grant(room="main", project=access_key(project), principals=["claude"], version=1,
                                    changed_by="owner", reason="synthetic"))
    return joined


async def _load(db, now):
    row = await db.get(RoomTaskRow, ("main", KEY))
    item = Item(kind=jobs.DELIVERY, id=KEY, body={
        "id": KEY, "room": "main", "task": KEY, "state": "queued", "at": jobs.stamp(now)})
    db.add(item)
    return item, row


async def _step(db, item, row, at, names=(NAME,)):
    """The session keeps polling, but never takes the card."""
    for inst in await db.scalars(select(Instance).where(Instance.label.in_(names))):
        listening(inst, at).last_seen_at = at
    await db.flush()
    await delivery._advance(db, item, row, at, server_dispatcher=True)
    return item.body["state"]


async def _exhaust(db, item, row, at, name=NAME):
    """Three requests with pauses of 2 and 10 minutes. Returns the time of the third miss."""
    assert await _step(db, item, row, at, (name,)) == "sent" and row.responsible == name
    for pause in pickup_backoff.PAUSES[:-1]:
        at += delivery_issue.ACK
        assert await _step(db, item, row, at, (name,)) == "waiting_executor"
        assert row.responsible == SERVER_DISPATCHER and pickup_backoff.EXHAUSTED not in item.body
        assert await _step(db, item, row, at + pause - SECOND, (name,)) == "waiting_executor"
        at += pause
        assert await _step(db, item, row, at, (name,)) == "sent"
    at += delivery_issue.ACK
    assert await _step(db, item, row, at, (name,)) == "waiting_executor"
    assert item.body[pickup_backoff.EXHAUSTED] == [name]
    return at


async def test_messages_without_listening_do_not_open_a_granted_route(sqlite_db):
    await _setup(sqlite_db)
    await add(sqlite_db, here(NAME, "claude"))
    for expected in ([], [NAME]):
        async with sqlite_db() as db:
            routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле")
            assert list(routes) == expected
        await listen(sqlite_db, NAME)


@pytest.mark.parametrize(("project", "principal", "name"), [("Vera", "claude", NAME), ("personal", "codex", "DOT")])
async def test_exhausted_card_has_one_reason_and_one_escalation(sqlite_db, project, principal, name):
    await _setup(sqlite_db, project, principal, name)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now, name)
        for minutes in (1, 15, pickup_backoff.RETRY // timedelta(minutes=1) - 1):
            assert await _step(db, item, row, at + timedelta(minutes=minutes), (name,)) == "waiting_executor"
        assert item.body["reason"].startswith("Три запроса") and name in item.body["reason"]
        assert row.responsible == SERVER_DISPATCHER and not row.lease_holder
        messages = list(await db.scalars(select(RoomMessageRow)))
        assert sum(m.to_agent == principal for m in messages) == 3
        alerts = [m for m in messages if m.to_agent != principal]
        # The coordinator's shared account must not receive a private card.
        assert len(alerts) == (project == "Vera")
        assert all(m.to_agent == "dot" and m.body.startswith(selection.PM) for m in alerts)
        events = await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == KEY))
        assert sum((e.text or "").startswith("Три запроса") for e in events) == 1
    # The owner sees the reason in Office even when no message may be sent.
    card = next(card for card in (await board_view()).items if card.task_id == KEY)
    assert card.attention_reason.startswith("Три запроса")


async def test_excluded_session_is_asked_again_after_the_retry_interval(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now)
        for _ in range(2):
            assert await _step(db, item, row, at + pickup_backoff.RETRY - SECOND) == "waiting_executor"
            at += pickup_backoff.RETRY
            assert await _step(db, item, row, at) == "sent" and row.responsible == NAME
            at += delivery_issue.ACK
            assert await _step(db, item, row, at) == "waiting_executor"
            assert item.body[pickup_backoff.EXHAUSTED] == [NAME]
        messages = list(await db.scalars(select(RoomMessageRow)))
        assert sum(m.to_agent == "claude" for m in messages) == 5
        # A slow retry belongs to the same exclusion, so the coordinator is not alerted again.
        assert sum(m.to_agent == "dot" for m in messages) == 1


async def test_new_exclusion_alerts_the_coordinator_again(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now)
        db.add(event("other", "claimed", agent="claude", session=NAME, at=at + SECOND))
        await _exhaust(db, item, row, at + pickup_backoff.PAUSES[-1])
        alerts = await db.scalars(select(RoomMessageRow).where(RoomMessageRow.to_agent == "dot"))
        assert len(list(alerts)) == 2


async def test_busy_session_is_not_reported_as_nobody_left(sqlite_db):
    await _setup(sqlite_db)
    await register_instance(principal="claude", label="Busy", session="Busy", client_info={"executor_model": SONNET})
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        held = task("held", status="in_progress", lease_holder="claude", holder_session="Busy",
                    lease_until=now + timedelta(days=1))
        db.add(held)
        at = await _exhaust(db, item, row, now) + timedelta(minutes=1)
        assert await _step(db, item, row, at, (NAME, "Busy")) == "waiting_executor"
        assert not item.body.get(pickup_backoff.EXHAUSTED) and "Три запроса" not in item.body["reason"]
        held.lease_holder, held.lease_until, held.status = None, None, "done"
        assert await _step(db, item, row, at + SECOND, (NAME, "Busy")) == "sent" and row.responsible == "Busy"


async def test_claim_without_a_session_name_lifts_the_exclusion(sqlite_db):
    joined = await _setup(sqlite_db)
    await add(sqlite_db, task("other"))
    missed = utc_naive_now() - timedelta(minutes=1)
    details = {pickup_backoff.MISSES: {NAME: {"count": 3, "at": jobs.stamp(missed),
                                            "binding": [joined["instance_id"], joined["epoch"]]}}}
    for expected in ([NAME], []):
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, ("main", KEY))
            assert (await pickup_backoff.assess(db, row, details, {}, utc_naive_now())).exhausted == expected
        if expected:
            await tasks.claim(room="main", task_id="other", agent="claude", instance=joined["instance"],
                              lease_seconds=60)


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
        assert await _step(db, item, row, at + delivery_issue.ACK) == "waiting_executor"
        assert item.body[pickup_backoff.MISSES][NAME]["count"] == 1


async def test_claim_of_any_card_lifts_the_exclusion_after_the_pause(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        at = await _exhaust(db, item, row, now)
        db.add(event("other", "claimed", agent="claude", session=NAME, at=at + SECOND))
        resume = at + pickup_backoff.PAUSES[0]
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
            at += delivery_issue.ACK


CYCLE = timedelta(minutes=10)


async def _visit(db, at, name, poll_s=0):
    """One visit of a session that walks its work once per cycle. poll_s only if it declares the interval."""
    inst = await db.scalar(select(Instance).where(Instance.label == name))
    listening(inst, at, poll_s=poll_s).last_seen_at = at
    await db.flush()


async def _tick(db, item, row, at):
    """The dispatcher pass alone. The session does not poll in between."""
    await delivery._advance(db, item, row, at, server_dispatcher=True)
    return item.body["state"]


@pytest.mark.parametrize("poll_s", [0, 600])
@pytest.mark.parametrize(("project", "principal", "name"), [("Vera", "claude", NAME), ("personal", "codex", "DOT")])
async def test_three_ten_minute_cycles_never_pause_the_session(sqlite_db, project, principal, name, poll_s):
    await _setup(sqlite_db, project, principal, name)
    async with sqlite_db() as db:
        at = utc_naive_now()
        item, row = await _load(db, at)
        for _ in range(3):
            await _visit(db, at, name, poll_s)
            assert await _tick(db, item, row, at) == "sent" and row.responsible == name
            assert item.body["deadline"] == jobs.stamp(at + delivery_issue.ACK)
            until = at + (CYCLE + pickup_backoff.MARGIN if poll_s else pickup_backoff.UNREAD)
            # The fixed 2 minutes counted a miss here and three of them paused the session for hours.
            for late in (delivery_issue.ACK, delivery_issue.ACK + delivery_hold.HOLD_CHECK, CYCLE - SECOND):
                assert await _tick(db, item, row, at + late) == "sent" and row.responsible == name
                assert pickup_backoff.closes_at(item.body) == row.next_checkpoint_at == until
            assert not item.body.get(pickup_backoff.MISSES) and pickup_backoff.EXHAUSTED not in item.body
            at += CYCLE
            await _visit(db, at, name, poll_s)
            row.lease_holder, row.holder_session, row.lease_until = principal, name, at + timedelta(hours=1)
            assert await _tick(db, item, row, at) == "accepted"
            # The card returns to the queue for the next cycle.
            row.lease_holder = row.holder_session = row.lease_until = None
            row.responsible = SERVER_DISPATCHER
            item.body = {"id": KEY, "room": "main", "task": KEY, "state": "queued", "at": jobs.stamp(at),
                         "attempt": item.body["attempt"] + 3}
        # One request per cycle, no repeats and no alert to the coordinator.
        assert [m.to_agent for m in await db.scalars(select(RoomMessageRow))] == [principal] * 3


async def test_visit_without_an_answer_is_a_miss(sqlite_db):
    await _setup(sqlite_db)
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        await _visit(db, now, NAME)
        assert await _tick(db, item, row, now) == "sent"
        assert await _tick(db, item, row, now + delivery_issue.ACK) == "sent"
        await db.flush()
        # The open request takes the slot of the session, but another one may already take the card.
        late = now + delivery_issue.ACK + SECOND
        assert (await selection.reserved_slots(db, "main", late))[NAME.casefold()] == 1
        assert not await queue_addressing._delivery_reserved(db, row, late, None)
        await _visit(db, now + CYCLE, NAME)
        end = now + pickup_backoff.UNREAD
        assert await _tick(db, item, row, end - SECOND) == "sent"
        assert await _tick(db, item, row, end) == "waiting_executor" and row.responsible == SERVER_DISPATCHER
        assert item.body[pickup_backoff.MISSES][NAME]["count"] == 1 and pickup_backoff.WAIT not in item.body


@pytest.mark.parametrize("delay", [delivery_issue.ACK, timedelta(minutes=5)])
async def test_unread_request_moves_to_another_listener_without_a_miss(sqlite_db, delay):
    await _setup(sqlite_db)
    await register_instance(principal="claude", label="Online", session="Online", client_info={"executor_model": SONNET})
    async with sqlite_db() as db:
        now = utc_naive_now()
        item, row = await _load(db, now)
        await _visit(db, now, NAME)
        assert await _tick(db, item, row, now) == "sent" and row.responsible == NAME
        if delay > delivery_issue.ACK:
            assert await _tick(db, item, row, now + delivery_issue.ACK) == "sent" and row.responsible == NAME
        await _visit(db, now + delay, "Online")
        assert await _tick(db, item, row, now + delay) == "sent" and row.responsible == "Online"
        assert item.body[pickup_backoff.MISSES][NAME]["count"] == 0 and pickup_backoff.WAIT not in item.body
        # The first session is not asked again before its next visit.
        found = await pickup_backoff.assess(db, row, item.body, {}, now + delay + pickup_backoff.PAUSES[0])
        assert NAME in found.blocked
        back = now + delay + pickup_backoff.PAUSES[0]
        await _visit(db, back, NAME)
        assert NAME not in (await pickup_backoff.assess(db, row, item.body, {}, back)).blocked


@pytest.mark.parametrize(("proof", "lifted"), [("claim", True), ("ack", True), ("other_ack", False), ("poll", False)])
async def test_proven_contact_shortens_the_pause(sqlite_db, proof, lifted):
    joined = await _setup(sqlite_db)
    async with sqlite_db() as db:
        at = utc_naive_now()
        row = await db.get(RoomTaskRow, ("main", KEY))
        details = {pickup_backoff.MISSES: {NAME: {"count": 2, "at": jobs.stamp(at),
                                                "binding": [joined["instance_id"], joined["epoch"]]}}}
        later = at + pickup_backoff.PAUSES[0]
        assert NAME in (await pickup_backoff.assess(db, row, details, {}, later)).blocked
        if proof == "claim":
            db.add(event("other", "claimed", agent="claude", session=NAME, at=at + SECOND))
        elif proof == "poll":
            await _visit(db, at + SECOND, NAME)
        else:
            db.add(RoomMessageRow(room="main", message_id="proof", from_agent="claude", from_session=NAME, body="ok",
                                  task_id=KEY if proof == "ack" else "other", status="ack", created_at=at + SECOND))
        await db.flush()
        assert (NAME in (await pickup_backoff.assess(db, row, details, {}, later)).blocked) != lifted


async def test_pause_after_a_miss_lasts_one_declared_cycle(sqlite_db):
    await _setup(sqlite_db, "personal", "codex", "DOT")
    async with sqlite_db() as db:
        at = utc_naive_now()
        await _visit(db, at, "DOT", 600)
        row = await db.get(RoomTaskRow, ("main", KEY))
        state = await pickup_backoff.assess(db, row, {}, {"DOT": at}, at)
        details = {pickup_backoff.MISSES: state.misses}
        # No request between two polls: the 2 minute pause grows to the cycle.
        for later, blocked in ((pickup_backoff.PAUSES[0], True), (CYCLE - SECOND, True), (CYCLE, False)):
            found = await pickup_backoff.assess(db, row, details, {}, at + later)
            assert ("DOT" in found.blocked) == blocked
    # An exclusion is short. Nobody is held for hours.
    assert timedelta(minutes=30) >= pickup_backoff.RETRY
    assert "30 мин" in pickup_backoff.reason(["DOT"])


async def test_declared_cycle_is_bounded_and_typed():
    now = utc_naive_now()
    mark = {"epoch": 1, "session": "S", "room": "main", "at": now.isoformat(), "poll_s": 600}
    info = {"session": "S", pm_presence.LISTENER: mark}
    ttl = timedelta(seconds=pm_presence.PULSE_TTL_S)
    assert pm_presence.listening_at(info, 1, "main", now + CYCLE + ttl - SECOND) == now
    assert pm_presence.listening_at(info, 1, "main", now + CYCLE + ttl) is None
    for value, expected in ((99999, pm_presence.MAX_POLL_S), (True, 0), ("600", 0), (-5, 0), (None, 0)):
        assert pm_presence.declared_poll({**info, pm_presence.LISTENER: {**mark, "poll_s": value}}, 1, "main") == expected
    assert pm_presence.declared_poll(info, 2, "main") == 0  # a new registration starts without a cycle


async def test_two_active_dots_share_one_count(sqlite_db):
    joined = {name: await register_instance(principal=name, label="DOT", session="DOT") for name in ("codex", "dot")}
    await add(sqlite_db, task(KEY))
    details, at = {}, utc_naive_now()
    for number, active in enumerate(("codex", "dot", "codex"), 1):
        async with sqlite_db() as db:
            at += timedelta(hours=1)
            (await db.get(Instance, joined[active]["instance_id"])).last_seen_at = at
            await db.flush()
            row = await db.get(RoomTaskRow, ("main", KEY))
            found = await pickup_backoff.assess(db, row, details, {"DOT": at}, at)
            assert found.misses["DOT"]["count"] == number
            details = {pickup_backoff.MISSES: found.misses}
    assert found.exhausted == ["DOT"]
    await register_instance(principal="dot", resume=joined["dot"]["instance"])
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY))
        assert not (await pickup_backoff.assess(db, row, details, {}, at)).exhausted
