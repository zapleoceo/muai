"""The quota of a card on PostgreSQL: it is counted under the lock of the broker admission, then the one of the files."""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from office_e4_synthetic import (  # noqa: E402
    SyntheticAccess,
    accept_offer,
    offered,
    open_task,
    outcome,
    ready_executor,
    set_policy,
)
from sqlalchemy import event, func, select, text, update  # noqa: E402
from test_office_batch_delivery_pg import _ask, _cards, _tokens  # noqa: E402
from test_office_batches_pg import _rule_on, _setup, _start_together  # noqa: E402
from test_office_broker_admission_pg import BROKER, _board, _Member  # noqa: E402
from test_room_pg import pg_db, pytestmark  # noqa: E402, F401

COUNT = "cards_left"


async def _report(principal, handle, used, label="one@example.invalid", *, provider="anthropic", ahead=timedelta()):
    from vera_shared.office.registry import passport

    now = datetime.now(UTC)
    limits = [{"window": name, "percent_used": used, "resets_at": (now + timedelta(hours=2)).isoformat(),
               "measured_at": (now + ahead).isoformat()} for name in ("5h", "week")]
    await passport.office_report(principal, handle, passport.UsageReport(passport.Profile(
        account_label=label, account_provider=provider), limits, "get_usage"), room_only=True)


async def _ready(db, monkeypatch, cards, sessions, used):
    """Sessions of one subscription."""
    from vera_shared.office import batch_quota

    count = batch_quota.cards_left
    _rule_on(monkeypatch)
    monkeypatch.setattr(batch_quota, COUNT, count)
    who = await _setup(db, cards, sessions)
    for handle in who:
        await _report("dot", handle, used)
    return who


def _projects(monkeypatch, *, pickup):
    """The project "office" either gives its cards by itself or waits for an offer."""
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office" if pickup else "")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "office")
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"claude:primary,{BROKER}:primary")


async def _broker(db, used):
    """A server executor of the same provider with a fresh answer of the broker, allowed to take cards."""
    from dataclasses import asdict

    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY
    from vera_shared.office.executors.broker_port import (
        BrokerAccount,
        BrokerQuotaWindow,
    )
    from vera_shared.office.executors.broker_run_state import LeaseHolder

    handle, now = await ready_executor(BROKER), datetime.now(UTC)
    await set_policy(db, [BROKER, "claude"])
    windows = tuple(BrokerQuotaWindow(name, used, (now + timedelta(hours=2)).isoformat(), now.isoformat())
                    for name in ("5h", "week"))
    ident = handle.split("~")[0]
    async with db() as s:
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident).values(
            runtime="aibroker-claude"))
        row = await s.get(RoomLeaseInstanceRow, ident)
        epoch = row.epoch
        row.client_info = {**(row.client_info or {}), ACCOUNT_KEY: {
            "epoch": epoch, "login": ["claude", "owner"], "answered_at": now.isoformat(),
            "account": asdict(BrokerAccount("owner", quota_windows=windows, fingerprint="a1" * 8))}}
    return LeaseHolder(BROKER, handle, ident, epoch, "agent:claude")


async def _pick(who, autoscale):
    """The pickup of the broker, inside its own admission when its scaling is on."""
    from vera_shared.office.executors.broker_pickup import pick_task

    free = frozenset({"office"})
    if not autoscale:
        return await pick_task(who, free, SyntheticAccess())
    me = _Member()
    async with _board(me).admission(me) as room:
        return await pick_task(who, free, SyntheticAccess(), admission=room)


async def _locks(db):
    """Who waits and who keeps: key of the lock -> granted, for each connection."""
    from vera_shared.office import file_barrier
    from vera_shared.office.executors.broker_reservations import ADMISSION_LOCK_KEY

    names = {ADMISSION_LOCK_KEY: "admission", file_barrier.LOCK_KEY: "files"}
    async with db() as s:
        rows = await s.execute(text("SELECT pid, (classid::bigint << 32) + objid::bigint, granted FROM pg_locks "
                                    "WHERE locktype = 'advisory' AND database = "
                                    "(SELECT oid FROM pg_database WHERE datname = current_database())"))
        found = {}
        for pid, key, granted in rows:
            if key in names:
                found.setdefault(pid, {})[names[key]] = granted
        return list(found.values())


async def _request(db, monkeypatch, way):
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    _projects(monkeypatch, pickup=way.startswith("server"))
    if way == "next":
        (one,) = await _ready(db, monkeypatch, _cards("a", 1), 1, 50)
        return lambda: _ask(one)
    if way == "claim":
        from vera_shared.room import tasks

        (one,) = await _ready(db, monkeypatch, _cards("a", 1), 1, 50)
        return lambda: tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=60, instance=one)
    await _ready(db, monkeypatch, [], 0, 50)
    await open_task(db, "t1")
    if way.startswith("server"):
        who = await _broker(db, 50.0)
        return lambda: _pick(who, way == "server-admitted")
    handle = await ready_executor()
    await set_policy(db, ["claude"])
    await _report("claude", handle, 50)
    offer = await offered(db, "t1")
    return lambda: accept_offer(handle, offer)


@pytest.mark.parametrize("way", ["next", "offer", "server", "server-admitted"])
async def test_the_admission_is_taken_before_the_files(pg_db, monkeypatch, way):  # noqa: F811
    """Somebody else keeps the files. The request waits for them with the admission already in its hands."""
    from vera_shared.office import file_barrier

    request = await _request(pg_db, monkeypatch, way)
    async with pg_db() as s:
        await file_barrier.enter(s)
        waiting = asyncio.create_task(request())
        async with asyncio.timeout(20):
            seen = []
            while not any(False in one.values() for one in seen):
                await asyncio.sleep(0.05)
                seen = await _locks(pg_db)
        inside = [{"admission": True}, {"files": False}] if way == "server-admitted" else [
            {"admission": True, "files": False}]
        assert sorted(map(sorted, map(dict.items, seen))) == sorted(map(sorted, map(dict.items, [{"files": True}, *inside])))
    assert await asyncio.wait_for(waiting, 20)


@pytest.mark.parametrize("way", ["next", "offer", "server", "claim"])
async def test_nobody_counts_while_the_admission_is_taken(pg_db, monkeypatch, way):  # noqa: F811
    from vera_shared.office.executors.broker_reservations import one_at_a_time

    request = await _request(pg_db, monkeypatch, way)
    started, leave = asyncio.Event(), asyncio.Event()

    async def _admission():
        async with one_at_a_time():
            started.set()
            await leave.wait()

    other = asyncio.create_task(_admission())
    await started.wait()
    waiting = asyncio.create_task(request())
    async with asyncio.timeout(20):
        while {"admission": False} not in await _locks(pg_db):
            await asyncio.sleep(0.05)
    assert not waiting.done()
    assert sorted(map(str, await _locks(pg_db))) == sorted(map(str, [{"admission": True}, {"admission": False}]))
    leave.set()
    await other
    assert await asyncio.wait_for(waiting, 20)


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("way", ["next", "offer", "server"])
async def test_without_the_mode_there_is_no_lock_and_no_look(pg_db, monkeypatch, way, mode):  # noqa: F811
    from vera_shared.db import engine as engine_module

    request, said = await _request(pg_db, monkeypatch, way), []
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    engine = engine_module._engine.sync_engine

    def _note(_conn, _cursor, statement, *_args):
        said.append(statement)

    event.listen(engine, "before_cursor_execute", _note)
    try:
        assert await request()
    finally:
        event.remove(engine, "before_cursor_execute", _note)
    assert said and not any("7365020403" in one or "pg_advisory_xact_lock(" in one or "account_label" in one and
                            "limits_measured_at >=" in one for one in said)


async def test_a_task_that_outlives_the_admission_has_no_part_in_its_lock(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.office.executors.broker_reservations import (
        one_at_a_time,
        take_turn,
    )

    _rule_on(monkeypatch)
    leave = asyncio.Event()

    async def _child():
        await leave.wait()
        async with pg_db() as s:
            await take_turn(s)
            return await _locks(pg_db)

    async with one_at_a_time():
        child = asyncio.create_task(_child())
        await asyncio.sleep(0)
        async with pg_db() as s:
            await take_turn(s)
            assert await _locks(pg_db) == [{"admission": True}]  # the one of the admission itself
    leave.set()
    assert await asyncio.wait_for(child, 10) == [{"admission": True}]


async def _given(db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now

    async with db() as s:
        return await s.scalar(select(func.count()).select_from(RoomTaskRow).where(
            RoomTaskRow.lease_until > utc_naive_now()))


@pytest.mark.parametrize("order", ["broker first", "session first", "at once", "at once, reversed"])
@pytest.mark.parametrize("autoscale", [False, True], ids=["plain", "admitted"])
async def test_the_last_place_stops_the_broker_and_not_a_session(
        pg_db, monkeypatch, autoscale, order):  # noqa: F811
    """Room for one card in each account, maybe of one subscription: the card of a session stops the broker, not the reverse."""
    _projects(monkeypatch, pickup=True)
    cards = [*_cards("a", 2), {"task_id": "o1", "project": "Office"}, {"task_id": "o2", "project": "Office"}]
    (one,) = await _ready(pg_db, monkeypatch, cards, 1, 80)
    who = await _broker(pg_db, 80.0)
    broker, session = lambda: _pick(who, autoscale), lambda: _ask(one)
    if order.startswith("at once"):
        both = [broker, session] if order == "at once" else [session, broker]
        got = await asyncio.wait_for(asyncio.gather(*(ask() for ask in both)), 30)
        assert got[both.index(session)]["task"]
        assert await _given(pg_db) == 1 + bool(got[both.index(broker)])
    elif order == "broker first":
        assert await broker() and (await session())["task"] and await _given(pg_db) == 2
    else:
        assert (await session())["task"] and await broker() is None and await _given(pg_db) == 1


@pytest.mark.parametrize("attempt", range(3))
async def test_two_acceptances_of_one_subscription_both_pass(
        pg_db, monkeypatch, attempt):  # noqa: F811
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    _projects(monkeypatch, pickup=False)
    await _ready(pg_db, monkeypatch, [], 0, 80)
    await set_policy(pg_db, ["claude"])
    who, offers = {}, []
    for n in range(2):
        handle = await ready_executor(session=f"S{n}", label=f"S{n}")
        await _report("claude", handle, 80, "one@example.invalid" if n else " ONE@example.invalid")
        who[handle.split("~")[0]] = handle
    for n in range(2):
        await open_task(pg_db, f"t{n}")
        offers.append(await offered(pg_db, f"t{n}"))
    from vera_shared.db.models_office_offers import OfficeOfferRow

    async with pg_db() as s:  # equal sessions are ranked by a random id, here each has its own offer
        for offer, ident in zip(offers, who, strict=True):
            await s.execute(update(OfficeOfferRow).where(OfficeOfferRow.offer_id == offer.offer_id).values(
                executor_id=ident))
            offer.executor_id = ident
    got = await asyncio.wait_for(asyncio.gather(*(
        outcome(accept_offer(who[offer.executor_id], offer)) for offer in offers)), 30)
    assert not [one for one in got if isinstance(one, Exception)] and await _given(pg_db) == 2


async def test_both_directions_at_once_never_wait_for_each_other(pg_db, monkeypatch):  # noqa: F811
    """The broker goes admission, files. The queue and the claims by number take both in this order."""
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks

    _projects(monkeypatch, pickup=True)
    monkeypatch.setenv("OFFICE_BROKER_RUN_QUOTA", "5h:0.1,week:0.1")  # the journal keeps what each turn has taken
    cards = [*_cards("a", 6), *({"task_id": f"o{n}", "project": "Office"} for n in range(6)),
             *({"task_id": f"n{n}", "auto_pickup": False, "paths": [f"n{n}.py"]} for n in range(2))]
    who = await _ready(pg_db, monkeypatch, cards, 2, 0)
    server = await _broker(pg_db, 0.0)
    given = []

    async def _back(instance):
        async with pg_db() as s:
            await s.execute(update(RoomTaskRow).where(RoomTaskRow.holder_instance == instance).values(
                status="open", lease_holder=None, lease_until=None, holder_instance=None))

    async def _queue(handle):
        for _ in range(8):
            given.append((await _ask(handle))["action"])
            await _back(handle.split("~")[0])

    async def _server():
        for turn in range(8):
            given.append(bool(await _pick(server, turn % 2)))
            await _back(server.instance_id)

    async def _by_number(n):
        for _ in range(12):
            await tasks.claim(room="main", task_id=f"n{n}", agent=f"p{n}", lease_seconds=60)

    await asyncio.wait_for(asyncio.gather(*map(_queue, who), _server(), _by_number(0), _by_number(1)), 60)
    assert given.count("claimed") == 16 and given.count(True) == 8


@pytest.mark.parametrize("attempt", range(3))
async def test_a_claim_by_number_and_the_queue_both_pass_at_the_last_place(pg_db, monkeypatch, attempt):  # noqa: F811
    from vera_shared.room import tasks

    one, two = await _ready(pg_db, monkeypatch, _cards("a", 3), 2, 80)
    got = await asyncio.wait_for(asyncio.gather(_ask(one), outcome(tasks.claim(
        room="main", task_id="a3", agent="dot", lease_seconds=60, instance=two))), 30)
    assert got[0]["task"] and not isinstance(got[1], Exception) and await _given(pg_db) == 2


@pytest.mark.parametrize("attempt", range(3))
async def test_ten_sessions_of_one_subscription_at_once_hold_ten_leases(pg_db, monkeypatch, attempt):  # noqa: F811
    from vera_shared.room import tasks

    cards = [{"task_id": f"p{n}", "paths": [f"p{n}.py"]} for n in range(10)]
    who = await _ready(pg_db, monkeypatch, cards, 10, 90)
    got = await asyncio.wait_for(asyncio.gather(*(outcome(tasks.claim(
        room="main", task_id=f"p{n}", agent="dot", lease_seconds=60, instance=handle))
        for n, handle in enumerate(who))), 60)
    assert not [one for one in got if isinstance(one, Exception)] and await _given(pg_db) == 10


@pytest.mark.parametrize("attempt", range(4))
async def test_two_sessions_at_once_do_not_spend_the_reserve_twice(pg_db, monkeypatch, attempt):  # noqa: F811
    """50% is spent, so four cards are left. The second session sees the leases of the first and gets one card."""
    who = await _ready(pg_db, monkeypatch, [*_cards("a", 3, priority=1), *_cards("b", 3)], 2, 50)
    _start_together(monkeypatch, 2)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sorted(len(_tokens(result)) for result in got) == [1, 3]
    assert {result["batch"].get("limited") for result in got} == {None, "reserve"}


async def test_a_database_error_in_the_look_does_not_stop_a_session(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.office import batch_quota

    async def _broken(s, *_args):
        await s.execute(text("SELECT 1 / 0"))

    (one,) = await _ready(pg_db, monkeypatch, _cards("a", 3), 1, 0)
    monkeypatch.setattr(batch_quota, "_own_report", _broken)
    result = await _ask(one)
    assert result["task"] and await _given(pg_db) == 1


@pytest.mark.parametrize("status", [None, "done"])
@pytest.mark.parametrize("attempt", range(3))
async def test_a_clock_that_is_ahead_does_not_stop_a_session(pg_db, monkeypatch, attempt, status):  # noqa: F811
    """The measurement names a time four minutes ahead, the lease is over before it."""
    from vera_shared.room import tasks

    who = await _ready(pg_db, monkeypatch, _cards("a", 2), 2, 80)
    for handle in who:
        await _report("dot", handle, 80, ahead=timedelta(minutes=4))

    async def _take(key, handle):
        card = await tasks.claim(room="main", task_id=key, agent="dot", lease_seconds=60, instance=handle)
        if status:
            await tasks.release(room="main", task_id=key, agent="dot", status=status, instance=handle,
                                fencing_token=card["fencing_token"])

    got = await asyncio.wait_for(asyncio.gather(*(
        outcome(_take(f"a{n}", handle)) for n, handle in enumerate(who))), 30)
    assert got == [None, None]


@pytest.mark.parametrize("attempt", range(3))
async def test_a_takeover_and_the_queue_both_pass_at_the_last_place(pg_db, monkeypatch, attempt):  # noqa: F811
    """The card in work belongs to another subscription, whoever takes it over begins to spend its own."""
    from vera_shared.room import tasks

    one, two, other = await _ready(pg_db, monkeypatch, _cards("a", 3), 3, 80)
    await _report("dot", other, 0, provider="openai")
    await tasks.claim(room="main", task_id="a2", agent="dot", lease_seconds=60, instance=other)
    got = await asyncio.wait_for(asyncio.gather(_ask(one), outcome(tasks.claim(
        room="main", task_id="a2", agent="dot", lease_seconds=60, instance=two, takeover=True))), 30)
    assert got[0]["task"] and not isinstance(got[1], Exception)


async def test_a_day_without_quota_does_not_end_the_offers(pg_db, monkeypatch):  # noqa: F811
    """Two passes at once write one entry, and once the quota is back they send one offer."""
    from office_e4_synthetic import router
    from sqlalchemy.orm.attributes import flag_modified
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.office.dispatch import live, retry, retry_repo, shadow
    from vera_shared.office.dispatch.canary import canary_projects
    from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY

    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 5.0)
    _projects(monkeypatch, pickup=False)
    await _ready(pg_db, monkeypatch, [], 0, 0)
    who, entry, offer = await _broker(pg_db, 86.0), RoomTaskEventRow, OfficeOfferRow
    await open_task(pg_db, "t1")

    async def _passes():
        return await asyncio.wait_for(asyncio.gather(*(retry.retry_due(router(), "main", "t1") for _ in range(2))), 30)

    async def _entries():
        async with pg_db() as s:
            return list(await s.scalars(select(entry.data["waits"].as_boolean()).where(
                entry.task_id == "t1", entry.data["action"].as_string() == retry_repo.NO_QUOTA).order_by(entry.id)))

    assert await live.offer_due(router(), "main", "t1") == 0
    assert await _entries() == [True]
    async with pg_db() as s:
        await s.execute(update(RoomTaskRow).values(created_at=RoomTaskRow.created_at - timedelta(hours=30)))
        await s.execute(update(entry).values(at=entry.at - timedelta(hours=30)))
        assert await retry_repo.candidates(s, "main", now=datetime.now(UTC).replace(tzinfo=None),
                                           projects=canary_projects(), missed=False) == ["t1"]
    assert await _passes() == [0, 0] and await _entries() == [True]
    async with pg_db() as s:
        row = await s.get(RoomLeaseInstanceRow, who.instance_id)
        for window in row.client_info[ACCOUNT_KEY]["account"]["quota_windows"]:
            window["percent_used"] = 0.0
        flag_modified(row, "client_info")
    assert sorted(await _passes()) == [0, 1]
    async with pg_db() as s:
        assert await s.scalar(select(func.count()).select_from(offer).where(offer.task_id == "t1")) == 1


@pytest.mark.parametrize(("minutes", "spent"), [(0, True), (-10, False)])
async def test_a_return_by_the_watchdog_is_the_end_of_the_work(pg_db, monkeypatch, minutes, spent):  # noqa: F811
    """Before the measurement the card costs nothing any more, after it the card is still not in the numbers."""
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office import batch_quota
    from vera_shared.room import tasks
    from vera_shared.room.lease_check import SEPARATOR

    one, other = await _ready(pg_db, monkeypatch, _cards("a", 2), 2, 80)
    await _report("dot", other, 0, provider="openai")
    await tasks.claim(room="main", task_id="a0", agent="dot", lease_seconds=60, instance=one)
    async with pg_db() as s:
        row = await s.get(RoomTaskRow, ("main", "a0"))
        s.add(RoomTaskEventRow(room="main", task_id="a0", kind="watchdog_action", agent="watchdog",
                               fencing_token=row.fencing_token, at=func.now(),
                               data={"action": "pm_requeue", "previous_holder": row.lease_holder}))
        row.status, row.lease_holder, row.lease_until, row.holder_instance = "open", None, None, None
        await s.flush()
        await s.execute(update(RoomTaskEventRow).values(at=RoomTaskEventRow.at + timedelta(minutes=minutes)))
    await tasks.claim(room="main", task_id="a0", agent="dot", lease_seconds=60, instance=other)
    async with pg_db() as s:
        left = await batch_quota.cards_left(s, one.partition(SEPARATOR)[0], ("main", "a1"))
    assert (left.cards == 0) is spent
