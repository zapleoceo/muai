"""Offers of batches on PostgreSQL: simultaneous acceptances, a race with the queue, repeats, refusal, expiry."""
from __future__ import annotations

import asyncio
import contextlib
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from office_e4_synthetic import (  # noqa: E402
    outcome,
    ready_executor,
    router,
    set_policy,
)
from sqlalchemy import event, func, select, update  # noqa: E402
from test_office_accept_pg import pg_db, pytestmark  # noqa: E402, F401
from test_office_batches_pg import LINKS, _rule_on, _start_together  # noqa: E402


async def _ask(handle, batch=None):
    from vera_shared.room.visit import visit_work

    return await visit_work(room="main", agent="claude", instance=handle, project=None, session=None, account=None,
                            lease_seconds=900, batch=batch)


async def _setup(db, monkeypatch, numbers, **cards):
    """numbers: how many cards each session named, None for silence. cards: how many of each result."""
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now

    _rule_on(monkeypatch)
    await set_policy(db, ["claude"])
    who = {}
    for n, number in enumerate(numbers):
        handle = await ready_executor(session=f"S{n}", label=f"S{n}", client_info={"session": f"S{n}"})
        assert (await _ask(handle, number))["action"] == "wait"
        who[handle.split("~")[0]] = handle
    async with db() as s:
        s.add_all([RoomTaskRow(room="main", task_id=f"{name}{n}", created_by="dima", project="Office",
                               auto_pickup=True, paths=[f"{name}/{n}.py"], refs=[{"kind": "url", "ref": LINKS[name]}],
                               created_at=utc_naive_now() - timedelta(seconds=1))
                   for name, count in cards.items() for n in range(count)])
    return who


async def _no_hurry(s):
    """An offer lives until its next round, about 4 seconds here. A slow runner must not turn that into a refusal."""
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.timeutil import utc_naive_now

    await s.execute(update(OfficeOfferRow).values(expires_at=utc_naive_now() + timedelta(minutes=5)))


async def _offers(db, sent):
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.office.dispatch import live

    assert await live.live_pass(router()) == sent
    async with db() as s:
        await _no_hurry(s)
        return list(await s.scalars(select(OfficeOfferRow).order_by(OfficeOfferRow.task_id)))


async def _accept(who, offer, batch=None):
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.dispatch.offer_batches import accepted_batch

    got = await office_accept("claude", who[offer.executor_id], offer.offer_id, offer.offer_epoch, batch=batch)
    given = await accepted_batch(offer.offer_id, got)
    return given and (given["id"], {card["task_id"]: card["fencing_token"] for card in given["cards"]})


async def _held(db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now

    found = {}
    async with db() as s:
        for row in await s.scalars(select(RoomTaskRow).where(RoomTaskRow.lease_until > utc_naive_now())):
            found.setdefault(row.holder_instance, set()).add(row.task_id)
    return found


async def _claims(db):
    from vera_shared.db.models_room import RoomTaskEventRow

    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow.task_id).where(RoomTaskEventRow.kind == "claimed")))


def _gather(*coros):
    return asyncio.wait_for(asyncio.gather(*map(outcome, coros)), 30)


def _all_given(got):
    """A refusal is shown with its reason."""
    refused = [repr(one) for one in got if not isinstance(one, tuple)]
    assert not refused, refused
    return got


@pytest.mark.parametrize("attempt", range(5))
async def test_two_sessions_accept_two_batches_at_once(pg_db, monkeypatch, attempt):  # noqa: F811
    who = await _setup(pg_db, monkeypatch, [4, 4], a=3, b=3)
    offers = await _offers(pg_db, 2)
    assert {offer.executor_id for offer in offers} == set(who) and await _held(pg_db) == {}
    one, two = _all_given(await _gather(*(_accept(who, offer) for offer in offers)))
    assert one[1] == {"a0": 1, "a1": 1, "a2": 1} and two[1] == {"b0": 1, "b1": 1, "b2": 1} and one[0] != two[0]
    assert await _held(pg_db) == {offers[0].executor_id: set(one[1]), offers[1].executor_id: set(two[1])}


async def test_companions_with_one_file_never_go_to_two_sessions(pg_db, monkeypatch):  # noqa: F811
    """a1 and b1 change the same file. Only the common lock shows the lease of one to the other."""
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch.offer_batches import OfferBatch

    fill, both = OfferBatch.fill, asyncio.Barrier(2)

    async def _hold(self, *args):
        await fill(self, *args)
        with contextlib.suppress(TimeoutError, asyncio.BrokenBarrierError):
            await asyncio.wait_for(both.wait(), 1)  # nobody else gets this far while the lock is ours

    who = await _setup(pg_db, monkeypatch, [4, 4], a=2, b=2)
    offers = await _offers(pg_db, 2)
    monkeypatch.setattr(OfferBatch, "fill", _hold)
    async with pg_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id.in_(("a1", "b1"))).values(paths=["same.py"]))
    got = _all_given(await _gather(*(_accept(who, offer) for offer in offers)))
    assert sorted(len(cards) for _, cards in got) == [1, 2], got


async def test_the_preview_neither_waits_for_locks_nor_minds_them(pg_db, monkeypatch):  # noqa: F811
    """Somebody holds the common lock and the row of a companion. The offer counts the card and is sent at once."""
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office import file_barrier
    from vera_shared.office.dispatch import live

    await _setup(pg_db, monkeypatch, [4], a=3)
    async with pg_db() as s:
        await file_barrier.enter(s)
        await s.execute(select(RoomTaskRow).where(RoomTaskRow.task_id == "a2").with_for_update())
        assert await asyncio.wait_for(live.offer_due(router(), "main", "a0"), 10) == 1
    async with pg_db() as s:
        sent = await s.scalar(select(RoomTaskEventRow.data).where(RoomTaskEventRow.kind == "offer_sent"))
    assert sent["batch_offer"] == [2, 2, 2]


@pytest.mark.parametrize("where", ["prepare", "fill"])
async def test_a_database_error_among_companions_leaves_the_lead(pg_db, monkeypatch, where):  # noqa: F811
    """PostgreSQL stops the whole transaction after an error, unless a savepoint takes it back."""
    from sqlalchemy import text
    from vera_shared.office.batch_delivery import BatchDelivery
    from vera_shared.room.task_queue import Picker

    who = await _setup(pg_db, monkeypatch, [4], a=3)
    (offer,) = await _offers(pg_db, 1)
    owner = Picker if where == "prepare" else BatchDelivery
    real = getattr(owner, where)

    async def _broken(self, s, *args):
        await real(self, s, *args)
        await s.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(owner, where, _broken)
    given = await _accept(who, offer)
    assert given is None if where == "prepare" else given[1] == {"a0": 1}
    assert await _held(pg_db) == {offer.executor_id: {"a0"}} and await _claims(pg_db) == ["a0"]


@pytest.mark.parametrize("attempt", range(6))
async def test_a_queue_claim_of_a_companion_races_with_the_accept(pg_db, monkeypatch, attempt):  # noqa: F811
    """The companion goes to exactly one of them, and its loss does not call off the rest."""
    from vera_shared.room import tasks
    from vera_shared.room.task_errors import TaskBusy

    who = await _setup(pg_db, monkeypatch, [4], a=4)
    (offer,) = await _offers(pg_db, 1)
    claim = tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=900)
    pair = [_accept(who, offer), claim]
    got = await _gather(*(pair if attempt % 2 else reversed(pair)))
    batch, claimed = got if attempt % 2 else reversed(got)
    assert set(batch[1]) | {"a1"} == {"a0", "a1", "a2", "a3"} and ("a1" in batch[1]) == isinstance(claimed, TaskBusy)
    assert sorted(await _claims(pg_db)) == ["a0", "a1", "a2", "a3"]


@pytest.mark.parametrize("attempt", range(4))
async def test_a_request_to_the_queue_at_the_same_moment(pg_db, monkeypatch, attempt):  # noqa: F811
    """The second session asks for work itself. No card has two holders and nobody is left with an error."""
    who = await _setup(pg_db, monkeypatch, [4, 4], a=3, b=3)
    (first, _) = await _offers(pg_db, 2)
    async with pg_db() as s:  # the second one has no offer, so it goes to the queue
        await s.execute(update(type(first)).where(type(first).offer_id != first.offer_id).values(state="declined"))
    other = next(handle for ident, handle in who.items() if ident != first.executor_id)
    _start_together(monkeypatch, 2)
    given, asked = await _gather(_accept(who, first), _ask(other))
    assert "a0" in given[1] and asked["action"] == "claimed"
    held, claims = await _held(pg_db), await _claims(pg_db)
    assert len(claims) == len(set(claims)) == sum(map(len, held.values()))
    assert held[first.executor_id] == set(given[1])


@pytest.mark.parametrize("attempt", range(5))
async def test_the_same_acceptance_at_once_and_again_is_one_batch(pg_db, monkeypatch, attempt):  # noqa: F811
    who = await _setup(pg_db, monkeypatch, [3], a=5)
    (offer,) = await _offers(pg_db, 1)
    got = await _gather(*(_accept(who, offer) for _ in range(3)))
    assert got[0] == got[1] == got[2] == await _accept(who, offer) and len(got[0][1]) == 3
    assert len(await _claims(pg_db)) == 3


async def test_a_partial_refusal_frees_only_that_card(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.room import tasks

    who = await _setup(pg_db, monkeypatch, [4, None], a=4)
    async with pg_db() as s:  # the session without a number is not in the ranking this time
        from vera_shared.db.models_office_registry import OfficeExecutorRow
        from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

        silent = await s.scalar(select(RoomLeaseInstanceRow.instance_id).where(RoomLeaseInstanceRow.label == "S1"))
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == silent).values(status="busy"))
    (offer,) = await _offers(pg_db, 1)
    given = await _accept(who, offer, 3)
    assert set(given[1]) == {"a0", "a1", "a2"}
    await tasks.release(room="main", task_id="a1", agent="claude", instance=who[offer.executor_id], status="open",
                        fencing_token=1, note="не мой профиль")
    assert await _accept(who, offer) == (given[0], {"a0": 1, "a2": 1})
    assert (await _ask(who[silent]))["task"]["task_id"] in {"a1", "a3"}
    assert (await _held(pg_db))[offer.executor_id] == {"a0", "a2"}


async def test_an_expired_offer_holds_nothing(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.timeutil import utc_naive_now

    who = await _setup(pg_db, monkeypatch, [4], a=3)
    (offer,) = await _offers(pg_db, 1)
    async with pg_db() as s:
        await s.execute(update(type(offer)).values(expires_at=utc_naive_now() - timedelta(seconds=1)))
    lost, asked = await _gather(_accept(who, offer), _ask(who[offer.executor_id]))
    assert isinstance(lost, OfferLost) and await _held(pg_db) == {offer.executor_id: {"a0", "a1", "a2"}}
    assert asked["batch"]["id"] and len(await _claims(pg_db)) == 3


async def test_a_card_locked_by_somebody_is_left_out(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.db.models_room import RoomTaskRow

    who = await _setup(pg_db, monkeypatch, [4], a=3)
    (offer,) = await _offers(pg_db, 1)
    async with pg_db() as s:
        await s.execute(select(RoomTaskRow).where(RoomTaskRow.task_id == "a1").with_for_update())
        assert set((await _accept(who, offer))[1]) == {"a0", "a2"}


async def test_the_cost_of_an_acceptance_with_300_cards(pg_db, monkeypatch):  # noqa: F811
    """The numbers are printed (pytest -s)."""
    import time

    from vera_shared.db import engine as engine_module
    from vera_shared.db.models_room import RoomTaskRow

    who, seen, cost = await _setup(pg_db, monkeypatch, [4], a=6), [], {}
    async with pg_db() as s:
        s.add_all([RoomTaskRow(room="main", task_id=f"c{n:03}", created_by="dima", project="Office", auto_pickup=True,
                               paths=[f"lib/{n}.py"], created_at=func.now() - timedelta(hours=1)) for n in range(294)])
    engine = engine_module._engine.sync_engine

    def _count(*_args):
        seen.append(1)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        from vera_shared.office.dispatch import live

        start = time.perf_counter()
        assert await live.offer_due(router(), "main", "a0") == 1
        cost["offer"] = (round((time.perf_counter() - start) * 1000), len(seen))
        async with pg_db() as s:
            from vera_shared.db.models_office_offers import OfficeOfferRow

            await _no_hurry(s)
            offer = await s.scalar(select(OfficeOfferRow))
        seen.clear()
        start = time.perf_counter()
        assert len((await _accept(who, offer))[1]) == 4
        cost["accept"] = (round((time.perf_counter() - start) * 1000), len(seen))
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    print(f"ms and queries: {cost}")
    assert max(count for _, count in cost.values()) < 200
