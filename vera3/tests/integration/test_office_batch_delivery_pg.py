"""Batches in one answer on PostgreSQL: simultaneous requests, repeated requests, locks and cost."""
from __future__ import annotations

import asyncio
import statistics
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from sqlalchemy import event, func, select, update  # noqa: E402
from test_office_batches_pg import (  # noqa: E402
    LINKS,
    _rule_on,
    _setup,
    _start_together,
)
from test_room_pg import pg_db, pytestmark  # noqa: E402, F401
from vera_shared.db import (  # noqa: E402, F401 - their tables are read here
    models_agents,
    models_console,
)


def _cards(name, count, **fields):
    return [{"task_id": f"{name}{n}", "refs": [{"kind": "url", "ref": LINKS[name]}],
             "paths": [f"{name}/{n}.py"]} | fields for n in range(count)]


async def _ask(instance, batch=4):
    from vera_shared.room.visit import visit_work

    return await visit_work(room="main", agent="dot", instance=instance, project=None, session=None, account=None,
                            lease_seconds=900, batch=batch)


def _tokens(result):
    return {card["task_id"]: card["fencing_token"] for card in (result.get("batch") or {}).get("cards", ())}


async def _claims(db):
    from vera_shared.db.models_room import RoomTaskEventRow

    async with db() as s:
        return [(row.task_id, row.fencing_token, row.data["batch"]) for row in await s.scalars(
            select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "claimed"))]


@pytest.mark.parametrize("attempt", range(5))
async def test_simultaneous_requests_get_different_batches(pg_db, monkeypatch, attempt):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _setup(pg_db, [*_cards("a", 3, priority=1), *_cards("b", 3)], 2)
    _start_together(monkeypatch, 2)
    got = [_tokens(result) for result in await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)]
    assert sorted(map(sorted, got)) == [["a0", "a1", "a2"], ["b0", "b1", "b2"]]
    assert len({batch for *_, batch in await _claims(pg_db)}) == 2


async def _named_earlier(db, cards, named, silent=0):
    """Sessions that named their number while the queue was empty, and sessions that never did."""
    from vera_shared.db.models_room import RoomTaskRow

    who = await _setup(db, [], named + silent)
    for one in who[:named]:
        assert (await _ask(one, 3))["action"] == "wait"
    async with db() as s:
        s.add_all([RoomTaskRow(room="main", created_by="dima", project="muai", auto_pickup=True, **card)
                   for card in cards])
    return who


@pytest.mark.parametrize("attempt", range(5))
async def test_simultaneous_requests_without_the_argument_get_batches(pg_db, monkeypatch, attempt):  # noqa: F811
    _rule_on(monkeypatch)
    who = await _named_earlier(pg_db, [*_cards("a", 3, priority=1), *_cards("b", 3)], 2)
    _start_together(monkeypatch, 2)
    got = [_tokens(result) for result in await asyncio.wait_for(
        asyncio.gather(*(_ask(one, None) for one in who)), 30)]
    assert sorted(map(sorted, got)) == [["a0", "a1", "a2"], ["b0", "b1", "b2"]]
    assert len({batch for *_, batch in await _claims(pg_db)}) == 2


@pytest.mark.parametrize("attempt", range(5))
async def test_nobody_holds_a_card_it_was_not_shown(pg_db, monkeypatch, attempt):  # noqa: F811
    """The third session knows nothing about batches and asks at the same moment."""
    from vera_shared.db.models_room import RoomTaskRow

    _rule_on(monkeypatch)
    who = await _named_earlier(pg_db, [*_cards("a", 4), *_cards("b", 4)], 2, silent=1)
    _start_together(monkeypatch, 3)
    got = await asyncio.wait_for(asyncio.gather(*(_ask(one, None) for one in who)), 30)
    shown = [set(_tokens(result)) or {result["task"]["task_id"]} for result in got]
    async with pg_db() as s:
        held = [set(await s.scalars(select(RoomTaskRow.task_id).where(
            RoomTaskRow.holder_instance == one.split("~")[0]))) for one in who]
    assert held == shown and "batch" not in got[2] and len(held[2]) == 1


@pytest.mark.parametrize("attempt", range(3))
async def test_five_at_once_share_no_card_and_no_file(pg_db, monkeypatch, attempt):  # noqa: F811
    """Cards of two results that also collide by files across the results."""
    _rule_on(monkeypatch)
    cards = [*_cards("a", 6), *_cards("b", 6)]
    for n, card in enumerate(cards):
        card["paths"] = [f"src/{n % 4}"]
    who = await _setup(pg_db, cards, 5)
    _start_together(monkeypatch, 5)
    got = [_tokens(result) for result in await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)]
    taken = [key for tokens in got for key in tokens]
    assert taken and len(taken) == len(set(taken)) == len(await _claims(pg_db))
    files = {card["task_id"]: card["paths"][0] for card in cards}
    places = [{files[key] for key in tokens} for tokens in got]
    assert all(not one & two for n, one in enumerate(places) for two in places[:n])


@pytest.mark.parametrize("attempt", range(5))
async def test_the_same_request_twice_at_once_is_one_batch(pg_db, monkeypatch, attempt):  # noqa: F811
    _rule_on(monkeypatch)
    (one,) = await _setup(pg_db, [*_cards("a", 3), *_cards("b", 3)], 1)
    _start_together(monkeypatch, 2)
    got = await asyncio.wait_for(asyncio.gather(_ask(one), _ask(one)), 30)
    assert sorted(result["action"] for result in got) == ["claimed", "continue"]
    assert got[0]["batch"] == got[1]["batch"] and len(await _claims(pg_db)) == 3


async def test_a_card_locked_by_somebody_is_left_out(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.db.models_room import RoomTaskRow

    _rule_on(monkeypatch)
    (one,) = await _setup(pg_db, _cards("a", 3), 1)
    async with pg_db() as s:
        await s.execute(select(RoomTaskRow).where(RoomTaskRow.task_id == "a1").with_for_update())
        assert sorted(_tokens(await asyncio.wait_for(_ask(one), 10))) == ["a0", "a2"]


async def test_a_database_error_on_one_card_spares_the_rest(pg_db, monkeypatch):  # noqa: F811
    from sqlalchemy import text
    from vera_shared.room import queue_picker

    record = queue_picker.record_event

    async def _broken(s, **fields):
        if fields["task_id"] == "a1":
            await s.execute(text("SELECT 1 / 0"))
        return await record(s, **fields)

    monkeypatch.setattr(queue_picker, "record_event", _broken)
    _rule_on(monkeypatch)
    (one,) = await _setup(pg_db, _cards("a", 3), 1)
    assert sorted(_tokens(await _ask(one))) == ["a0", "a2"] == sorted(key for key, *_ in await _claims(pg_db))


async def test_reports_on_two_cards_at_once_do_not_block_each_other(pg_db, monkeypatch):  # noqa: F811
    """Each report also prolongs the other card, so the two transactions want both rows."""
    from vera_shared.room import task_progress

    _rule_on(monkeypatch)
    (one,) = await _setup(pg_db, _cards("a", 4), 1)
    tokens = _tokens(await _ask(one))
    for _ in range(10):
        await asyncio.wait_for(asyncio.gather(*(task_progress.progress(
            room="main", task_id=key, agent="dot", instance=one, fencing_token=fence, result="шаг")
            for key, fence in tokens.items())), 20)


async def test_a_released_card_is_free_for_the_next_one_at_once(pg_db, monkeypatch):  # noqa: F811
    from vera_shared.room import tasks

    _rule_on(monkeypatch)
    one, two = await _setup(pg_db, _cards("a", 3), 2)
    await _ask(one)
    await tasks.release(room="main", task_id="a1", agent="dot", instance=one, status="open", fencing_token=1)
    assert _tokens(await _ask(two)) == {"a1": 2}
    assert sorted(_tokens(await _ask(one))) == ["a0", "a2"]


async def test_the_cost_on_300_cards(pg_db, monkeypatch):  # noqa: F811
    """The numbers are printed (pytest -s). idle: ten other sessions wait for work and each of them is checked."""
    from vera_shared.db import engine as engine_module
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.office import fitness
    from vera_shared.timeutil import utc_naive_now

    withheld = fitness.withheld

    async def _asked_for_real(*args):
        await withheld(*args)
        return fitness.Needs()

    _rule_on(monkeypatch)
    monkeypatch.setattr(fitness, "withheld", _asked_for_real)
    who = await _setup(pg_db, [*_cards("a", 6, priority=1), *(
        {"task_id": f"c{n:03}", "paths": [f"lib/{n}.py"]} for n in range(294))], 11)
    seen, found = [], {}
    engine = engine_module._engine.sync_engine

    def _count(*_args):
        seen.append(1)

    event.listen(engine, "before_cursor_execute", _count)
    for name, mode, batch in (("off", "off", None), ("off, asked", "off", 4), ("on", "on", None),
                              ("on, batch", "on", 4), ("on, batch, idle", "on", 4)):
        monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
        if "idle" in name:
            async with pg_db() as s:
                for row in await s.scalars(select(RoomLeaseInstanceRow)):
                    row.client_info = {**row.client_info, "_office_listener": {
                        "epoch": row.epoch, "session": row.client_info["session"], "room": "main", "pool": True,
                        "at": utc_naive_now().isoformat()}}
        times = []
        for _ in range(7):
            async with pg_db() as s:
                await s.execute(update(RoomTaskRow).values(status="open", lease_holder=None, lease_until=None))
                await s.execute(RoomTaskEventRow.__table__.delete())
            seen.clear()
            start = time.perf_counter()
            result = await _ask(who[0], batch=batch)
            times.append(time.perf_counter() - start)
            assert len(_tokens(result)) == (4 if "batch" in name else 0)
        found[name] = (round(statistics.median(times) * 1000), len(seen))
    event.remove(engine, "before_cursor_execute", _count)
    print(f"ms and queries: {found}")
    assert found["off"][1] == found["off, asked"][1]
    assert found["on"][1] <= found["off"][1] + 10 and found["on, batch"][1] <= found["on"][1] * 5


async def test_stages_for_the_board(pg_db, monkeypatch):  # noqa: F811
    """The same SQL reads JSON and picks the lease of an event on PostgreSQL."""
    from dashboard.console.live_repo import changed_tasks
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.batch_stages import batch_stages
    from vera_shared.room import tasks
    from vera_shared.timeutil import utc_naive_now

    _rule_on(monkeypatch)
    (one,) = await _setup(pg_db, _cards("a", 3, paths=["a.py"]), 1)
    tokens = _tokens(await _ask(one))
    await tasks.release(room="main", task_id="a0", agent="dot", instance=one, status="open",
                        fencing_token=tokens["a0"])
    async with pg_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "a1").values(personal=True))
        last = await s.scalar(select(func.max(RoomTaskEventRow.id)))
    keys, now = {("main", key) for key in tokens}, utc_naive_now()
    async with pg_db() as s:
        found = {key: (stage.name, stage.after) for (_, key), stage in (await batch_stages(s, keys, now)).items()}
        assert found == {"a0": ("returned", ()), "a1": ("next", ()), "a2": ("waiting", ("другая карточка",))}
        # only the release of a0 is new, the other two get new stages from it
        assert await changed_tasks(s, last - 1, 500, now) == (last, sorted(keys))


async def test_the_numbers_of_every_screen(pg_db, monkeypatch):  # noqa: F811
    """The SQL of the proof of a start and of the batch of a lease, through every reader that uses it."""
    from dashboard.console import (
        agent_usage,
        card_accounting,
        card_accounting_repo,
        desktop_gantt,
        office_telemetry_current,
        office_telemetry_work_repo,
        repo,
        task_effort,
    )
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.batch_stages import reserved
    from vera_shared.room.task_events import record_event
    from vera_shared.timeutil import utc_naive_now

    _rule_on(monkeypatch)
    (one,) = await _setup(pg_db, _cards("a", 4), 1)
    assert len(_tokens(await _ask(one))) == 4
    async with pg_db() as s:
        row = await s.get(RoomTaskRow, ("main", "a2"))
        await record_event(s, room="main", task_id="a2", kind="metadata_updated", agent="dot", session=row.holder_session,
                           fencing_token=row.fencing_token, data={"session_run": {"state": "start", "stage": "work", "instance": one}})
        await record_event(s, room="main", task_id="a1", kind="metadata_updated", agent="dot", session=row.holder_session,
                           fencing_token=row.fencing_token, data={"title": "new"})
    now = utc_naive_now()
    async with pg_db() as s:
        held = await repo.live_leases(s, now)
        assert await reserved(s, held, now) == {("main", key) for key in ("a0", "a1", "a3")}
        tasks = await office_telemetry_current._tasks(s, "main", None)
        states = (await office_telemetry_current._current(s, "main", now, tasks))["tasks"]["states"]
        assert states == {"working": 1, "reserved": 3}
        found = [(await task_effort.task_effort(s, "main", key, now))["performers"] for key in ("a1", "a2")]
        assert found[0] == [] and len(found[1]) == 1
        # a Broker run brings its boundaries as JSON
        row = await s.get(RoomTaskRow, ("main", "a3"))
        row.created_at = now - timedelta(minutes=1)
        began, end = (f"{(now - timedelta(seconds=ago)).isoformat()}+00:00" for ago in (30, 10))
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "a3").values(at=now - timedelta(minutes=1)))
        await record_event(s, room="main", task_id="a3", kind="progress", agent="dot", session=row.holder_session,
                           fencing_token=row.fencing_token, at=now - timedelta(seconds=40),
                           data={"broker_run": {"state": "started", "run_id": 7, "principal": "dot"}})
        await record_event(s, room="main", task_id="a3", kind="progress", agent="dot", session=row.holder_session,
                           fencing_token=row.fencing_token, at=now, data={"broker_run": {"state": "settled", "run_id": 7, "work": [[began, end]]}})
        for spoiled in ("abc", 7.5, True, 2**40, {"a": 1}, None):  # one bad record must not break every lane
            await record_event(s, room="main", task_id="a3", kind="progress", agent="dot", session=row.holder_session,
                               fencing_token=row.fencing_token, at=now, data={"broker_run": {"state": "settled", "run_id": spoiled, "work": [[began, end]]}})
            await record_event(s, room="main", task_id="a3", kind="metadata_updated", agent="dot", session=row.holder_session,
                               fencing_token=row.fencing_token, at=now, data={"session_run": {
                                   "state": "stop", "run_id": spoiled, "instance": one, "usage": [{"model": "m"}]}})
    lanes = {lane.task_id: [bar.kind for bar in lane.bars] for lane in (await desktop_gantt.desktop_gantt()).items}
    assert lanes == {"a0": ["reserved"], "a1": ["reserved"], "a2": ["reserved", "running"], "a3": ["reserved", "held", "work", "held"]}
    assert "a1" not in str(await agent_usage.agent_usage(1, 0))
    async with pg_db() as s:
        card = await card_accounting.card_accounting(s, "main", "a3", now)
        assert (card["work"]["seconds"], card["holding"]["marked"]) == (20, 20)
        found = await office_telemetry_work_repo.work_data(s, "main", now - timedelta(hours=1), now, {"a3": None})
        assert [(row["busy_ms"], row["runs"]) for row in found["agents"]] == [(20_000, 1)]
        assert await card_accounting_repo.read_spent_runs(s, "main", ["dot"], now - timedelta(hours=1), now) == []
