"""Whose work a Broker run is: the card, the Gantt and the usage give one number. All data is synthetic."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.console.agent_usage import agent_usage
from dashboard.console.card_accounting import card_accounting
from dashboard.console.desktop_gantt import desktop_gantt
from dashboard.console.task_effort import task_effort
from sqlalchemy import delete
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _screens(db, *marks) -> tuple[dict, dict, dict]:
    """Minutes of work by agent on the Gantt and in the usage, and the card: its work and its holding. Now is minute 61."""
    began = utc_naive_now() - timedelta(minutes=61)

    def at(minute):
        return began + timedelta(minutes=minute)

    def row(minute, kind, agent, fence, data=None):
        if work := (data or {}).get("broker_run", {}).get("work"):
            spans = [[f"{at(m).isoformat()}+00:00" for m in span] for span in work]
            data = {"broker_run": {**data["broker_run"], "work": spans}}
        if (mark := (data or {}).get("session_run")) and mark["state"] == "stop" and "run_id" not in mark:
            data = {"session_run": {**mark, "run_id": started[-1] if started else 0}}
        return RoomTaskEventRow(room="main", task_id="T", kind=kind, agent=agent, fencing_token=fence, at=at(minute), data=data)

    async with db() as s:
        await s.execute(delete(RoomTaskEventRow))
        await s.merge(RoomTaskRow(room="main", task_id="T", title="T", created_by="owner", status="open", project="muai", created_at=at(0),
                                  updated_at=at(60)))
        started: list[int] = []
        for mark in marks:  # one by one: the journal is read in the order of its numbers
            s.add(written := row(*mark))
            await s.flush()
            if (written.data or {}).get("session_run", {}).get("state") == "start":
                started.append(written.id)
    gantt: dict[str, int] = {}
    for lane in (await desktop_gantt()).items:
        for bar in lane.bars:
            if bar.kind == "work":
                name = bar.session or bar.agent
                gantt[name] = gantt.get(name, 0) + round((bar.end - bar.start).total_seconds() / 60)
    usage: dict[str, int] = {}
    for spent in (await agent_usage(2, 0))["rows"]:
        if spent["work_ms"]:
            usage[spent["agent"]] = usage.get(spent["agent"], 0) + round(spent["work_ms"] / 60_000)
    async with db() as s:
        effort = await task_effort(s, "main", "T", utc_naive_now())
        row = await card_accounting(s, "main", "T", utc_naive_now())
    assert row["work"]["seconds"] == effort["work_seconds"]  # plan and fact
    return gantt, usage, {**(effort["holding"] or {}), "work": effort["work_seconds"], "missing": {m["kind"] for m in row["missing"]}}


def _claim(minute, agent, fence, instance, kind="claimed"):
    return minute, kind, agent, fence, {"to_instance" if kind == "rebind" else "instance_id": instance}


def _run(minute, state, writer, fence, *work):
    """`dot` sent the run, `writer` wrote the line."""
    mark = {"state": state, "run_id": 7, "principal": "dot"}
    return minute, "progress", writer, fence, {"broker_run": {**mark, "work": list(work)} if work else mark}


FIRST = (_claim(0, "dot", 1, "li-1"), _run(1, "started", "dot", 1))


async def test_a_run_settled_by_the_next_holder_is_not_his_work(sqlite_db):
    taken = _claim(40, "codex", 2, "li-9")
    late, end = _run(60, "settled", "codex", 2, (2, 60)), (60, "released", "codex", 2)
    gantt, usage, card = await _screens(sqlite_db, *FIRST, (40, "released", "dot", 1), taken, late, end)
    assert gantt == usage == {"dot": 38} and card["work"] == card["marked"] == 38 * 60
    # the lease ended in silence, or the start is not recorded: still nothing for the next holder
    for first in (FIRST, FIRST[:1]):
        gantt, usage, card = await _screens(sqlite_db, *first, taken, late, end)
        assert gantt == usage == {"dot": 38} and card["work"] == 38 * 60 and card["at_least"]


@pytest.mark.parametrize("again", [
    ((30, "released", "dot", 1), _claim(50, "dot", 2, "li-1")), (_claim(30, "dot", 2, "li-2", "rebind"),)])
async def test_a_late_result_counts_for_the_holding_of_its_start(sqlite_db, again):
    """The same agent returns the card and takes it again, or another registration of it goes on."""
    gantt, usage, card = await _screens(
        sqlite_db, *FIRST, *again, _run(60, "settled", "dot", 2, (2, 60)), (60, "released", "dot", 2))
    assert gantt == usage == {"dot": 28} and card["work"] == card["marked"] == 28 * 60


async def test_a_reconnect_of_the_same_registration_goes_on(sqlite_db):
    gantt, usage, card = await _screens(sqlite_db, *FIRST, _claim(30, "dot", 2, "li-1", "rebind"),
                                        _run(60, "settled", "dot", 2, (2, 60)), (60, "released", "dot", 2))
    assert gantt == usage == {"dot": 58} and card["work"] == card["marked"] == 58 * 60


async def test_work_that_began_after_the_holding_is_a_known_zero(sqlite_db):
    """Sent at 1, the card is returned at 30, the Broker worked from 35: nobody had the card then."""
    again = ((30, "released", "dot", 1), _claim(50, "dot", 2, "li-1"))
    gantt, usage, card = await _screens(
        sqlite_db, *FIRST, *again, _run(60, "settled", "dot", 2, (35, 60)), (60, "released", "dot", 2))
    assert gantt == usage == {} and card["work"] == 0 and "unmarked" in card["missing"] and "bounds" not in card["missing"]


async def test_work_without_a_known_holding_stays_on_the_card(sqlite_db):
    """An old card without a record of the taking: the boundaries are true, only the holder is not known."""
    done = _run(60, "settled", "dot", 1, (2, 60))
    gantt, _, card = await _screens(sqlite_db, FIRST[1], done)
    assert gantt == {} and card["work"] == 58 * 60
    # the same if another agent had the card: its holding does not cut the run
    taken = (_claim(40, "codex", 2, "li-9"), _run(48, "settled", "codex", 2, (42, 55)), (50, "released", "codex", 2))
    gantt, _, card = await _screens(sqlite_db, *taken)
    assert gantt == {} and card["work"] == 13 * 60
