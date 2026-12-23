"""Batches on PostgreSQL: executors who ask at one moment get different cards of different batches."""
from __future__ import annotations

import asyncio

import pytest
from test_room_pg import pg_db, pytestmark  # noqa: F401

LINKS = {"a": "https://github.com/o/r/pull/1", "b": "https://github.com/o/r/pull/2"}


async def _setup(db, cards, executors):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.lease_instances import register_instance

    async with db() as s:
        s.add_all([RoomTaskRow(room="main", created_by="dima", project="muai", auto_pickup=True, **card)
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
    from vera_shared.office import fitness

    async def _fits(*_args):
        return fitness.Needs()

    monkeypatch.setattr(fitness, "withheld", _fits)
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
        {"task_id": f"{name}{n}", "priority": 1 if name == "a" else 2, "refs": [{"kind": "url", "ref": url}]}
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


async def test_every_card_goes_to_one_executor(pg_db, monkeypatch):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _setup(pg_db, [{"task_id": f"c{n}", "refs": [{"kind": "url", "ref": LINKS["a"]}]}
                               for n in range(3)], 5)
    _start_together(monkeypatch, 5)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sorted(filter(None, got)) == ["c0", "c1", "c2"]
