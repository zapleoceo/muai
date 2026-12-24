"""One figure of actual work on every screen, whatever stops are recorded during a run. All data is synthetic."""
from __future__ import annotations

import random
from datetime import timedelta

import pytest
from dashboard.console.card_accounting import card_accounting
from dashboard.console.desktop_gantt import CONFLICT, desktop_gantt
from dashboard.console.task_estimate import task_estimate
from sqlalchemy import update
from test_run_owner_screens import _claim, _run, _screens
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
HOURS = 10


def _session(minute, state, fence=1, instance="li-1", agent="dot"):
    mark = {"state": state, "stage": "work", "instance": instance}
    return minute, "metadata_updated", agent, fence, {"session_run": {**mark, "usage": []} if state == "stop" else mark}


def _pause(minute, kind, agent="dot"):
    return minute, kind, agent, 1, {"by": "owner"} if agent == "owner" else None


async def _one_figure(db, *marks) -> dict:
    """Checks that all screens say the same and gives it: minutes of work, of the conflict and of waiting."""
    gantt, usage, card = await _screens(db, *marks)
    async with db() as s:
        await s.execute(update(RoomTaskRow).values(estimate_hours=HOURS))
        first = marks[0][0]
        at = utc_naive_now() - timedelta(minutes=61 - first)
        s.add(RoomTaskEventRow(id=10**6, room="main", task_id="T", kind="metadata_updated", agent="dot", at=at,
                               data={"estimate_hours": HOURS}))
        await s.flush()
        left = (await task_estimate(s, await s.get(RoomTaskRow, ("main", "T")), utc_naive_now())).remaining_seconds
        plan = await card_accounting(s, "main", "T", utc_naive_now())
        await s.rollback()
    marked = [b for lane in (await desktop_gantt()).items for b in lane.bars if b.label == CONFLICT]
    conflict = round(sum((b.end - b.start for b in marked), timedelta()).total_seconds() / 60)
    work = round((card["work"] or 0) / 60)
    remainder = 0 if left is None else round((HOURS * 3600 - left) / 60)
    said = {"gantt": sum(gantt.values()), "usage": sum(usage.values()), "estimate": remainder, "holding": round((card["marked"] or 0) / 60)}
    assert said == dict.fromkeys(said, work), marks
    assert plan["paused_seconds"] == conflict * 60, marks
    held = card["marked"] or 0, card["waited"], card["unmarked"]
    assert sum(held) == card["seconds"], marks
    return {"work": work, "conflict": conflict, "waited": round(card["waited"] / 60)}


STOPS = {
    "pause": (_pause(20, "paused"), _pause(30, "resumed")),
    "pause of the owner": (_pause(20, "paused", "owner"), _pause(30, "resumed", "owner")),
    "wait": ((20, "waiting", "dot", 1, {"until_seconds": 600}),),
    "wait over the end": ((20, "waiting", "dot", 1, {"until_seconds": 1800}),),
    "block": ((20, "blocked", "dot", 1), (30, "unblocked", "dot", 1)),
    "question": ((20, "question", "dot", 1, {"qid": 1}), (30, "ack_answer", "dot", 1, {"qid": 1})),
}


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("source", ["session", "broker"])
async def test_a_stop_inside_a_run_changes_no_figure(sqlite_db, stop, source):
    """A run from 10 to 40 with a stop from 20 to 30: thirty minutes everywhere."""
    began, ended = ((_session(10, "start"), _session(40, "stop")) if source == "session"
                    else (_run(10, "started", "dot", 1), _run(40, "settled", "dot", 1, (10, 40))))
    found = await _one_figure(sqlite_db, _claim(0, "dot", 1, "li-1"), began, *STOPS[stop], ended, (60, "released", "dot", 1))
    assert found == {"work": 30, "conflict": 10 if "pause" in stop else 0, "waited": 10 if stop == "wait over the end" else 0}


@pytest.mark.parametrize("seed", range(40))
async def test_random_journals_give_one_figure(sqlite_db, seed):
    """Two holdings with runs of a session and of the Broker, pauses, waits and blocks in any order."""
    pick = random.Random(seed)
    marks, number = [], 0
    for fence, (start, end) in enumerate(((0, pick.randint(15, 28)), (30, 60)), 1):
        marks.append(_claim(start, "dot", fence, "li-1"))
        minutes = sorted(pick.sample(range(start + 1, end), 9))
        running = False
        for minute in minutes:
            what = pick.choice(("run", "run", "run", "broker", "pause", "owner", "wait", "block", "report"))
            if what == "run":
                running = not running
                marks.append(_session(minute, "start" if running else "stop", fence))
            elif what == "broker":
                number += 1
                sent = _run(minute, "started", "dot", fence)
                late = fence == 1 and pick.random() < 0.3  # the result comes in the next holding
                done = (_run(45, "settled", "dot", 2, (minute, 44)) if late
                        else _run(min(minute + 7, end), "settled", "dot", fence, (minute, min(minute + 7, end))))
                marks += [(*mark[:4], {"broker_run": {**mark[4]["broker_run"], "run_id": number}}) for mark in (sent, done)]
            elif what == "wait":
                marks.append((minute, "waiting", "dot", fence, {"until_seconds": 60 * pick.randint(2, 12)}))
            elif what == "report":
                marks.append((minute, "progress", "dot", fence))
            else:
                kinds = ("blocked", "unblocked") if what == "block" else ("paused", "resumed")
                marks.append((minute, pick.choice(kinds), "owner" if what == "owner" else "dot", fence,
                              {"by": "owner"} if what == "owner" else None))
        marks.append((end, "released", "dot", fence))
    order = {"claimed": 0, "released": 2}
    marks.sort(key=lambda mark: (mark[0], order.get(mark[1], 1)))
    await _one_figure(sqlite_db, *marks)


@pytest.mark.parametrize("number", ["abc", 7.5, {"a": 1}, [7], "", -7])
async def test_a_spoiled_number_of_a_run_is_no_work(sqlite_db, number):
    mark = {"state": "settled", "run_id": number, "principal": "dot", "work": [(2, 50)]}
    stop = {"state": "stop", "run_id": number, "instance": "li-1", "usage": []}
    found = await _one_figure(
        sqlite_db, _claim(0, "dot", 1, "li-1"), (1, "progress", "dot", 1, {"broker_run": {**mark, "state": "started", "work": None}}),
        (50, "progress", "dot", 1, {"broker_run": mark}), _session(51, "start"),
        (55, "metadata_updated", "dot", 1, {"session_run": stop}), (60, "released", "dot", 1))
    assert found["work"] == 0
