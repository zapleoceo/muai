"""The barrier of files on PostgreSQL: of two requests at one moment for a shared file exactly one wins."""
from __future__ import annotations

import asyncio
import itertools
import statistics
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from office_broker_fake import FakeBroker  # noqa: E402
from office_e4_synthetic import (  # noqa: E402
    accept_offer,
    offered,
    open_task,
    ready_executor,
    set_policy,
)
from sqlalchemy import select, update  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from test_office_batches_pg import _ask, _rule_on, _setup  # noqa: E402
from test_office_broker_executor import _ready, env  # noqa: E402, F401
from test_room_pg import pg_db, pytestmark  # noqa: E402, F401

HOUR = timedelta(hours=1)


async def _claim(key, agent, **fields):
    from vera_shared.room import tasks

    return await tasks.claim(room="main", task_id=key, agent=agent, lease_seconds=600, **fields)


async def _accept(key, agent):
    from vera_shared.room import handoff

    return await handoff.accept(room="main", task_id=key, agent=agent)


async def _outcome(coro):
    """True: got a card. A refusal of the barrier is False, anything else is an error of the test."""
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.room.handoff import HandoffError
    from vera_shared.room.tasks import TaskBusy

    try:
        return bool(await coro)
    except (TaskBusy, HandoffError, OfferLost) as exc:
        assert str(exc).startswith("files_busy: "), exc
        return False


def _slow_check(monkeypatch):
    """Without the common lock both requests would be between the check and the lease here."""
    from vera_shared.office import file_barrier

    refusal = file_barrier.refusal

    async def _slow(*args, **kwargs):
        found = await refusal(*args, **kwargs)
        await asyncio.sleep(0.4)
        return found

    monkeypatch.setattr(file_barrier, "refusal", _slow)


async def _live(db):
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.timeutil import utc_naive_now

    async with db() as s:
        return sorted(await s.scalars(select(Task.task_id).where(Task.lease_until > utc_naive_now())))


async def _handed(db, key, agent):
    """A card whose sender is already gone, so only the acceptance gives it a holder."""
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.room import handoff
    from vera_shared.timeutil import utc_naive_now

    async with db() as s:
        await s.execute(update(Task).where(Task.task_id == key).values(
            status="in_progress", lease_holder="gemini", fencing_token=1, lease_until=utc_naive_now() + HOUR))
    await handoff.offer(room="main", task_id=key, agent="gemini", fencing_token=1, to_agent=agent)
    async with db() as s:
        await s.execute(update(Task).where(Task.task_id == key).values(lease_until=utc_naive_now() - HOUR))


async def _request(db, way, key, who, monkeypatch):
    """Prepares one way to take the card and returns the request itself."""
    from vera_shared.db.models_room import RoomTaskRow as Task

    if way == "claim":
        return _claim(key, f"claimer-{key}")
    if way == "handoff":
        await _handed(db, key, f"taker-{key}")
        return _accept(key, f"taker-{key}")
    if way == "next":
        return _ask(who)
    await open_task(db, f"offer-{key}")  # the offers and the server executor work in the project "office"
    async with db() as s:
        await s.execute(update(Task).where(Task.task_id == f"offer-{key}").values(paths=["src/a.py"]))
    if way == "server":
        ex = await _ready(db, FakeBroker())
        ex._pick_at = 0.0
        return ex._pick()
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    handle = await ready_executor()
    await set_policy(db, ["claude"])
    return accept_offer(handle, await offered(db, f"offer-{key}"))


@pytest.mark.parametrize("ways", [
    ("claim", "claim"), ("claim", "next"), ("claim", "handoff"), ("handoff", "handoff"), ("handoff", "next"),
    ("offer", "claim"), ("offer", "handoff"), ("offer", "next"), ("server", "claim"), ("server", "handoff")],
    ids="-".join)
async def test_one_of_two_requests_at_one_moment_wins(pg_db, env, monkeypatch, ways):  # noqa: F811
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    _rule_on(monkeypatch)
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office" if "server" in ways else "muai")
    project = "Office" if {"server", "offer"} & set(ways) else "muai"
    own = [n for n, way in enumerate(ways) if way not in ("offer", "server")]
    # `next` may take only the card made for it: the other one belongs to the other request
    (who,) = await _setup(pg_db, [{"task_id": f"c{n}", "paths": ["src", "src/a.py"][n:n + 1],
                                   "project": project, "priority": 0, "auto_pickup": ways[n] == "next"} for n in own], 1) \
        if own else (None,)
    requests = [await _request(pg_db, way, f"c{n}" if n in own else str(n), who, monkeypatch)
                for n, way in enumerate(ways)]
    _slow_check(monkeypatch)
    got = await asyncio.wait_for(asyncio.gather(*map(_outcome, requests)), 30)
    assert sorted(got) == [False, True], got
    assert len(await _live(pg_db)) == 1


async def test_free_files_do_not_stop_each_other(pg_db, monkeypatch):  # noqa: F811
    _rule_on(monkeypatch)
    await _setup(pg_db, [{"task_id": f"c{n}", "paths": [f"src/{n}.py"]} for n in range(4)], 0)
    assert all(await asyncio.gather(*(_outcome(_claim(f"c{n}", f"a{n}")) for n in range(4))))


@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_mixed_load_has_no_deadlock_and_no_second_writer(pg_db, monkeypatch, mode):  # noqa: F811
    """Claims, renewals, moves, handoffs and pickups of the same cards in every order."""
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.room import handoff, tasks
    from vera_shared.room.handoff import HandoffError
    from vera_shared.room.tasks import StaleLease, TaskBusy
    from vera_shared.timeutil import utc_naive_now

    _rule_on(monkeypatch)
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    who = await _setup(pg_db, [{"task_id": f"c{n}", "priority": n % 4, "paths": [f"src/{n % 3}.py"]}
                               for n in range(9)], 3)
    names = [handle.split("~")[0] for handle in who]
    broken = []

    async def _step(n, turn):
        key, agent = f"c{(n * 5 + turn * 7) % 9}", "dot"
        try:
            held = await (_claim(key, agent, instance=who[n]) if turn % 2 else _claim(key, f"p{n}"))
            agent, handle = held["lease_holder"], who[n] if turn % 2 else None
            ours = {"room": "main", "task_id": key, "agent": agent, "instance": handle}
            await tasks.update(**ours, fencing_token=held["fencing_token"], project="muai", extend_seconds=60)
            if turn % 3:
                await tasks.release(**ours, fencing_token=held["fencing_token"], status="open")
            else:
                await handoff.offer(**ours, fencing_token=held["fencing_token"], to_agent=f"q{n}")
                got = await handoff.accept(room="main", task_id=key, agent=f"q{n}")
                await tasks.release(room="main", task_id=key, agent=f"q{n}", fencing_token=got["fencing_token"],
                                    status="open")
        except (TaskBusy, HandoffError, StaleLease):
            pass
        except DBAPIError as exc:
            broken.append(exc)
        await _ask(who[n])

    async def _watch():
        while True:
            async with pg_db() as s:
                rows = (await s.execute(select(Task.paths, Task.lease_holder, Task.holder_instance).where(
                    Task.lease_until > utc_naive_now()))).all()
            for one, two in itertools.combinations(rows, 2):
                same = one.lease_holder == two.lease_holder == "dot" and one.holder_instance == two.holder_instance
                if one.paths == two.paths and not same:
                    broken.append((one, two))
            await asyncio.sleep(0.01)

    async def _run(n):
        for turn in range(12):
            await _step(n, turn)
            async with pg_db() as s:  # one statement: what `next` took goes back to the queue
                await s.execute(update(Task).where(Task.holder_instance == names[n]).values(
                    status="open", lease_holder=None, lease_until=None, holder_instance=None))

    watch = asyncio.create_task(_watch())
    await asyncio.wait_for(asyncio.gather(*(_run(n) for n in range(3))), 60)
    watch.cancel()
    assert not broken if mode == "on" else not [item for item in broken if isinstance(item, Exception)]


async def test_the_barrier_takes_its_lock_before_any_row(pg_db, monkeypatch):  # noqa: F811
    """While somebody is inside the barrier, a waiting claim must not keep the row of its card."""
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.office import file_barrier

    _rule_on(monkeypatch)
    await _setup(pg_db, [{"task_id": "c0", "paths": ["a.py"]}], 0)
    async with pg_db() as s:
        await file_barrier.enter(s)
        waiting = asyncio.create_task(_claim("c0", "claude"))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        assert await s.scalar(select(Task.task_id).where(Task.task_id == "c0").with_for_update(nowait=True))
    assert (await waiting)["lease_holder"] == "claude"


async def test_a_claim_among_300_cards_stays_quick(pg_db, monkeypatch):  # noqa: F811
    """The numbers are printed (pytest -s), the limit is wide."""
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.timeutil import utc_naive_now

    _rule_on(monkeypatch)
    await _setup(pg_db, [{"task_id": f"c{n:03}", "paths": [f"lib/{n}.py"]} for n in range(300)], 0)
    async with pg_db() as s:
        await s.execute(update(Task).where(Task.task_id < "c020").values(
            status="in_progress", lease_holder="gemini", lease_until=utc_naive_now() + HOUR))
    found = {}
    for mode in ("off", "shadow", "on"):
        monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
        times, again = [], []
        for n in range(100, 115):
            for spent in (times, again):  # a new lease, then its renewal
                start = time.perf_counter()
                await _claim(f"c{n + 20 * len(found)}", "claude")
                spent.append(time.perf_counter() - start)
        found[mode] = tuple(round(statistics.median(spent) * 1000, 1) for spent in (times, again))
    print(f"claim and renewal, ms: {found}")
    assert found["on"][0] < found["off"][0] + 500


@pytest.mark.parametrize("late_first", [True, False])
@pytest.mark.parametrize("freed", [True, False])
async def test_late_write_and_a_claim_over_its_files_never_both_win(pg_db, monkeypatch, late_first, freed):  # noqa: F811
    """Two cards, two connections: the rows differ, so only the barrier can tell them apart."""
    from vera_shared.db.models_room import RoomTaskEventRow as Event
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.room import tasks, watchdog
    from vera_shared.timeutil import utc_naive_now

    _rule_on(monkeypatch)
    await _setup(pg_db, [{"task_id": key, "paths": ["src/a.py"]} for key in ("mine", "theirs")], 0)
    await _claim("mine", "gemini")
    async with pg_db() as s:
        await s.execute(update(Task).where(Task.task_id == "mine").values(lease_until=utc_naive_now() - HOUR))
    if freed:
        await watchdog.check_task("main", "mine", utc_naive_now() + 9 * HOUR)
    _slow_check(monkeypatch)
    late = tasks.update(room="main", task_id="mine", agent="gemini", fencing_token=1, note="поздний итог")
    first, second = (late, _claim("theirs", "codex")) if late_first else (_claim("theirs", "codex"), late)
    one = asyncio.create_task(first)
    await asyncio.sleep(0.15)
    results = await asyncio.gather(one, second, return_exceptions=True)
    assert isinstance(results[0], dict), results
    assert "files_busy" in str(results[1])
    assert await _live(pg_db) == (["mine"] if late_first else ["theirs"])
    if not late_first:
        assert isinstance(results[1], tasks.StaleLease)
        async with pg_db() as s:
            assert await s.scalar(select(Event.data).where(Event.text == "поздний итог")) == {"late_text": True}
