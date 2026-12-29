"""Batches on PostgreSQL: executors who ask at one moment get different cards of different batches."""
from __future__ import annotations

import asyncio
import statistics
import sys
import time
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from office_broker_fake import FakeBroker  # noqa: E402
from office_e4_synthetic import open_task  # noqa: E402
from sqlalchemy import event, update  # noqa: E402
from test_office_broker_executor import _ready, env  # noqa: E402, F401
from test_room_pg import pg_db, pytestmark  # noqa: E402, F401

LINKS = {"a": "https://github.com/o/r/pull/1", "b": "https://github.com/o/r/pull/2"}


async def _setup(db, cards, executors):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.lease_instances import register_instance

    async with db() as s:
        s.add_all([RoomTaskRow(room="main", created_by="dima", **{"project": "muai", "auto_pickup": True} | card)
                   for card in cards])
    return [(await register_instance(principal="dot", label=f"E{n}", session=f"E{n}",
                                     client_info={"session": f"E{n}"}))["instance"] for n in range(executors)]


async def _ask(instance):
    from vera_shared.room.task_queue import next_task

    got = await next_task(room="main", agent="dot", project=None, lease_seconds=60, session=None,
                          account=None, instance=instance)
    return got and got["task_id"]


def _rule_on(monkeypatch):
    """Files and pull requests need a passport of a coder. That check is not the subject here."""
    from vera_shared.office import batch_quota, fitness, quota_order
    from vera_shared.office.batch_quota import Left

    async def _fits(*_args):
        return fitness.Needs()

    async def _plenty(*_args):
        return Left(100, "reserve")

    monkeypatch.setattr(fitness, "withheld", _fits)
    monkeypatch.setattr(batch_quota, "cards_left", _plenty)
    monkeypatch.setattr(quota_order, "UNKNOWN", Left(100, "reserve"))  # of a caller without an instance
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")


def _start_together(monkeypatch, parties):
    """Every executor makes its plan before anyone claims."""
    from vera_shared.office.batch_queue import BatchQueue

    barrier, look = asyncio.Barrier(parties), BatchQueue._look

    async def _look(self, *args):
        found = await look(self, *args)
        await barrier.wait()
        return found

    monkeypatch.setattr(BatchQueue, "_look", _look)


@pytest.mark.parametrize("attempt", range(3))
async def test_simultaneous_executors_get_different_batches(pg_db, monkeypatch, attempt):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _setup(pg_db, [
        {"task_id": f"{name}{n}", "priority": 1 if name == "a" else 2, "refs": [{"kind": "url", "ref": url}],
         "paths": [f"{name}{n}.py"]}
        for name, url in LINKS.items() for n in (1, 2)], 2)
    _start_together(monkeypatch, 2)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sorted(key[0] for key in got) == ["a", "b"]


async def test_simultaneous_executors_never_share_files(pg_db, monkeypatch):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _setup(pg_db, [{"task_id": f"c{n}", "paths": ["vera3/a.py"]} for n in range(4)], 4)
    _start_together(monkeypatch, 4)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sum(key is not None for key in got) == 1


async def test_simultaneous_executors_take_distinct_cards_without_files(pg_db, monkeypatch):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _setup(pg_db, [{"task_id": f"c{n}"} for n in range(4)], 4)
    _start_together(monkeypatch, 4)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sorted(filter(None, got)) == ["c0", "c1", "c2", "c3"]


async def test_every_card_goes_to_one_executor(pg_db, monkeypatch):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _setup(pg_db, [{"task_id": f"c{n}", "refs": [{"kind": "url", "ref": LINKS["a"]}],
                                "paths": [f"c{n}.py"]} for n in range(3)], 5)
    _start_together(monkeypatch, 5)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sorted(filter(None, got)) == ["c0", "c1", "c2"]


async def test_a_server_executor_takes_turns_with_the_others(pg_db, env, monkeypatch):  # noqa: F811
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.batch_queue import BatchQueue

    (session,) = await _setup(pg_db, [], 1)
    server = await _ready(pg_db, FakeBroker())
    _rule_on(monkeypatch)
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office")
    for key in ("t1", "t2"):
        await open_task(pg_db, key)
    async with pg_db() as s:
        await s.execute(update(RoomTaskRow).values(paths=["a.py"]))
    _start_together(monkeypatch, 2)
    allows = BatchQueue.allows

    async def _slow(self, *args):
        found = await allows(self, *args)
        await asyncio.sleep(0.5)  # without the common lock both would pass the check here
        return found

    monkeypatch.setattr(BatchQueue, "allows", _slow)
    server._pick_at = 0.0
    mine, theirs = await asyncio.wait_for(asyncio.gather(_ask(session), server._pick()), 30)
    assert bool(mine) != bool(theirs), (mine, theirs)


@pytest.mark.parametrize("busy", [False, True])
async def test_a_queue_of_300_cards_stays_quick(pg_db, monkeypatch, busy):  # noqa: F811
    """The numbers are printed (pytest -s), the limits are wide: only the order matters."""
    from vera_shared.db import engine as engine_module
    from vera_shared.db.models_room import RoomTaskRow

    _rule_on(monkeypatch)
    who = await _setup(pg_db, [{"task_id": "held", "priority": 0, "paths": ["src/a.py"]}], 2)
    assert await _ask(who[0]) == "held"
    async with pg_db() as s:
        s.add_all([RoomTaskRow(room="main", created_by="dima", project="muai", auto_pickup=True,
                               task_id=f"c{n:03}", paths=["src" if busy else f"lib/{n}.py"]) for n in range(299)])
        s.add(RoomTaskRow(room="main", created_by="dima", project="muai", auto_pickup=True, priority=3,
                          task_id="last", paths=["docs"]))
    seen, found = [], {}
    engine = engine_module._engine.sync_engine

    def _count(*_args):
        seen.append(1)

    event.listen(engine, "before_cursor_execute", _count)
    for mode in ("off", "shadow", "on"):
        monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
        times = []
        for _ in range(5):
            async with pg_db() as s:
                await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id != "held").values(
                    status="open", lease_holder=None, lease_until=None))
            seen.clear()
            start = time.perf_counter()
            assert await _ask(who[1])
            times.append(time.perf_counter() - start)
        found[mode] = (round(statistics.median(times) * 1000), len(seen))
    event.remove(engine, "before_cursor_execute", _count)
    print(f"busy={busy} ms and queries: {found}")
    assert found["shadow"][1] <= found["off"][1] + 9 and found["on"][1] <= found["off"][1] + 20
    assert found["on"][0] < found["off"][0] + 1000
