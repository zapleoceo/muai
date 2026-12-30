"""One rule for every number: a card given in a batch is work only from a confirmed start."""
from __future__ import annotations

import sys
from datetime import datetime, time, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import agent_usage as agent_usage_module
from dashboard.console import desktop_gantt
from dashboard.console.agent_usage import agent_usage
from dashboard.console.agents_screen import _count
from dashboard.console.inbox.feed import _summary
from dashboard.console.presence import lease_ends
from dashboard.console.task_effort import task_effort
from dashboard.console.waits import item_stages
from dashboard.tasks_service import load_tabs
from sqlalchemy import select, update
from test_office_batch_delivery import OTHER_PR
from test_office_batch_stages import (
    SAME,
    _add,
    _ask,
    _board,
    _events,
    _family,
    _give_back,
    _join,
    _names,
    _progress,
    _row,
    _statements,
    _taken,
    _wait,
    coder,  # noqa: F401
    on,  # noqa: F401
)
from test_office_self_pickup import _card
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.batch_claims import turn_began
from vera_shared.office.batch_stages import reserved
from vera_shared.room import (
    owner_actions,
    owner_task_actions,
    recovery,
    task_progress,
    tasks,
)
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.session_runs import report_run
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)
# queries of one request, counted on master c3639435, without this rule and without the archive of registrations
# stuck: one of the nine reads the journal revision, by which overlapping polls share the board (shared_read.py)
PLAIN = {"overview": 19, "agents": 16, "stuck": 9, "office/telemetry": 18, "desktop/gantt": 5}


@pytest.fixture
def cold_poll_reads(monkeypatch):
    # Query-growth checks must measure computation, rather than a warm snapshot.
    monkeypatch.setattr("dashboard.tasks_service._board._ttl", 0)
    monkeypatch.setattr("dashboard.console.overview._snapshot._read._ttl", 0)


async def _run(db, key, state="start", **fields):
    """The event a session writes about its own run (room.session_runs), by hand to be able to spoil it."""
    row = await _row(db, key)
    async with db() as s:
        await record_event(s, **{"room": "main", "task_id": key, "kind": "metadata_updated", "agent": row.lease_holder,
                                 "session": row.holder_session, "fencing_token": row.fencing_token,
                                 "data": {"session_run": {"state": state, "stage": "work", "instance": row.holder_instance or ""}},
                                 **fields})


async def _age(db, delta, *kinds):
    async with db() as s:
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind.in_(kinds)).values(
            at=utc_naive_now() - delta))


async def _numbers(db) -> dict:
    """What every screen says about the cards in hand: (in work, in reserve)."""
    async with client(console_app()) as api:
        async def get(path):
            reply = await api.get("/console/api/" + path)
            assert reply.status_code == 200, path
            return reply.json()

        board, overview, agents = await get("queue/board"), await get("overview"), await get("agents")
        stuck, telemetry, gantt = await get("stuck"), await get("office/telemetry"), await get("desktop/gantt")
    stages = [item.get("batch", {}).get("stage") for item in board["items"]]
    people = [e for e in overview["executors"] if e["tasks"] or e.get("reserved")]
    groups = {g["key"]: g["count"] for g in stuck["areas"]["all"]["groups"]}
    states = telemetry["current"]["tasks"]["states"]
    last = [max(lane["bars"], key=lambda bar: bar["end"])["kind"] for lane in gantt["items"] if lane["bars"]]
    return {
        "board": (stages.count("active"), sum(s in ("given", "next", "waiting") for s in stages)),
        "header": (sum(len(e["tasks"]) for e in people), sum(len(e.get("reserved", [])) for e in people)),
        "stuck": (groups["fresh"], groups.get("reserved", 0)),
        "telemetry": (states.get("working", 0), states.get("reserved", 0)),
        "gantt": (sum(kind in ("work", "held", "running", "unknown") for kind in last), last.count("reserved")),
        "busy": (sum(e["state"] == "busy" for e in people), agents["counters"]["busy"],
                 sum(s["cards_in_work"] for a in agents["accounts"] for s in a["sessions"])),
    }


def _agree(found, active, reserve):
    assert {key: value for key, value in found.items() if key != "busy"} == dict.fromkeys(
        ("board", "header", "stuck", "telemetry", "gantt"), (active, reserve))
    assert found["busy"] == (min(active, 1), min(active, 1), active)


@pytest.mark.parametrize("fields", [{}, SAME])
@pytest.mark.parametrize("start", [_run, None])
async def test_every_number_is_the_same(sqlite_db, on, fields, start) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(4, **fields))
    _agree(await _numbers(sqlite_db), 0, 4)
    await (start(sqlite_db, "a1") if start else _progress(sqlite_db, one, "a1"))
    _agree(await _numbers(sqlite_db), 1, 3)


async def test_the_mark_the_office_writes_is_a_start_and_its_end_undoes_nothing(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(4))
    for state in ("start", "stop"):
        await report_run(room="main", task_id="a1", agent="dot", instance=one, state=state,
                         fencing_token=(await _row(sqlite_db, "a1")).fencing_token)
        _agree(await _numbers(sqlite_db), 1, 3)


async def test_the_batch_of_another_session_hides_no_work(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(2))
    await _run(sqlite_db, "a1")
    two = await _taken(sqlite_db, *(_card(key, refs=OTHER_PR, paths=[key]) for key in ("b1", "b2")),
                       who="Two")  # the newest batch of the Office
    async with sqlite_db() as s:
        ends = {ident: (held, work) for ident, held, work in await s.execute(
            select(Instance.instance_id, *lease_ends(utc_naive_now())))}
    (held, work), (other, idle) = (ends[handle.split("~")[0]] for handle in (one, two))
    assert held and work and other and idle is None
    async with client(console_app()) as api:
        found = (await api.get("/console/api/overview")).json()["registrations"]
    assert {r["session_name"]: r["presence"] for r in found} == {"One": "working", "Two": "free"}


async def test_a_start_out_of_turn_is_still_a_start(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(4, **SAME))
    await _run(sqlite_db, "a3")
    _agree(await _numbers(sqlite_db), 1, 3)
    found = (await _board())["a3"]
    (mark,) = await _events(sqlite_db, "a3", "metadata_updated")
    assert (found.stage, found.since, found.reported, found.after) == ("active", mark.at, False, ["a1", "a2"])


@pytest.mark.parametrize("fields", [
    {"fencing_token": 7}, {"fencing_token": None}, {"data": {"session_run": {"state": "stop"}}},
    {"data": {"title": "new"}}, {"data": None}, {"kind": "heartbeat"}])
async def test_other_events_start_nothing(sqlite_db, on, fields) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(4))
    await _run(sqlite_db, "a1", **fields)
    _agree(await _numbers(sqlite_db), 0, 4)


async def test_a_start_survives_a_reconnect_and_ends_with_the_return(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(4))
    await _run(sqlite_db, "a1")
    again = (await register_instance(principal="dot", label="One", session="One", client_info={"session": "One"},
                                     resume=one))["instance"]
    for key in ("a1", "a2", "a3", "a4"):
        await tasks.claim(room="main", task_id=key, agent="dot", instance=again, lease_seconds=900)
    _agree(await _numbers(sqlite_db), 1, 3)
    await _give_back(sqlite_db, again, "a1")
    await _give_back(sqlite_db, again, "a2")
    found = await _numbers(sqlite_db)
    assert found["board"] == found["header"] == found["telemetry"] == (0, 2) and found["stuck"][1] == 2
    # a new lease outside the batch is an ordinary one: taken means in work
    await tasks.claim(room="main", task_id="a2", agent="codex", lease_seconds=600)
    assert (await _numbers(sqlite_db))["header"] == (1, 2)


async def test_a_pause_does_not_start_a_card(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(4))
    await _wait(sqlite_db, one, "a1")
    found = await _numbers(sqlite_db)
    assert found["header"] == (0, 4) and found["telemetry"] == (0, 3) and found["board"] == (0, 3)
    for state in ("blocked", "unblocked", "paused", "resumed"):
        await task_progress.set_state(room="main", task_id="a2", agent="dot", instance=one, state=state, reason="нет",
                                      fencing_token=(await _row(sqlite_db, "a2")).fencing_token)
        assert (await _numbers(sqlite_db))["telemetry"][0] == (await _numbers(sqlite_db))["gantt"][0] == 0, state
    await owner_actions.pause_by_owner(room="main", task_id="a3", reason="позже")
    await owner_actions.resume_by_owner(room="main", task_id="a3", reason="дальше")
    found = await _numbers(sqlite_db)
    assert found["header"] == (0, 4) and found["board"] == found["telemetry"] == (0, 3) and found["gantt"][0] == 0
    async with client(console_app()) as api:
        lanes = (await api.get("/console/api/desktop/gantt")).json()["items"]
    assert not {"work", "held", "running"} & {bar["kind"] for lane in lanes for bar in lane["bars"]}


async def test_the_bar_of_work_is_between_the_marks(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(2))
    await _age(sqlite_db, 3 * HOUR, "claimed")
    await _run(sqlite_db, "a1")
    (claim,), (mark,) = await _events(sqlite_db, "a1"), await _events(sqlite_db, "a1", "metadata_updated")
    async with client(console_app()) as api:
        lanes = (await api.get("/console/api/desktop/gantt")).json()
        spent = {key: (await api.get(f"/console/api/tasks/main/{key}")).status_code for key in ("a1", "a2")}
    bars = {lane["task_id"]: [(b["kind"], b["start"], b["end"]) for b in lane["bars"]] for lane in lanes["items"]}
    given, began = claim.at.isoformat(), mark.at.isoformat()
    assert bars["a1"] == [("reserved", given, began), ("running", began, lanes["now"])]
    assert [bar[0] for bar in bars["a2"]] == ["reserved"] and set(spent.values()) == {200}


async def _seconds(db, key) -> tuple[dict, dict]:
    """The bars of the Gantt by kind and the numbers of the card."""
    async with client(console_app()) as api:
        lanes = (await api.get("/console/api/desktop/gantt")).json()["items"]
    spent: dict[str, float] = {}
    for bar in next(lane["bars"] for lane in lanes if lane["task_id"] == key):
        length = datetime.fromisoformat(bar["end"]) - datetime.fromisoformat(bar["start"])
        spent[bar["kind"]] = spent.get(bar["kind"], 0) + length.total_seconds()
    async with db() as s:
        return spent, await task_effort(s, "main", key, utc_naive_now())


async def _moved(db, key, **ago):
    """Sets the time of the marks of one card, in seconds before now. Runs are named start and stop."""
    now = utc_naive_now()
    async with db() as s:
        for row in await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == key)):
            name = ((row.data or {}).get("session_run") or {}).get("state") or row.kind
            if name in ago:
                row.at = now - timedelta(seconds=ago[name])


@pytest.mark.parametrize("alone", [False, True])
async def test_ten_seconds_of_a_run_are_ten_seconds_of_work(sqlite_db, on, monkeypatch, alone) -> None:  # noqa: F811
    """claim 0, start 10, stop 20, release 60: the rule of the review of PR 665, written by the Office itself."""
    if alone:
        monkeypatch.delenv("OFFICE_PM_BATCHES")
        await _add(sqlite_db, *_family(1))
        one = await _join("One")
        await tasks.claim(room="main", task_id="a1", agent="dot", instance=one, lease_seconds=900)
    else:
        one = await _taken(sqlite_db, *_family(2))
    for state in ("start", "stop"):
        await report_run(room="main", task_id="a1", agent="dot", instance=one, state=state,
                         fencing_token=(await _row(sqlite_db, "a1")).fencing_token)
    await _give_back(sqlite_db, one, "a1")
    # The report splits work by days, so the marks stand at a fixed noon, not around a midnight.
    noon = datetime.combine(utc_naive_now().date(), time(12))
    for module in (sys.modules[__name__], agent_usage_module, desktop_gantt):
        monkeypatch.setattr(module, "utc_naive_now", lambda: noon)
    # The cards are made by the real clock: after a real noon they would be younger than their own marks.
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(created_at=noon - HOUR))
    await _moved(sqlite_db, "a1", claimed=60, start=50, stop=40, released=0)
    spent, effort = await _seconds(sqlite_db, "a1")
    assert spent == ({"held": 50, "work": 10} if alone else {"reserved": 10, "work": 10, "held": 40})
    assert effort["work_seconds"] == 10 and effort["performers"]
    # the card and its accounting say the same, and the time in hand has a name of its own
    assert effort["holding"] == {"seconds": 60, "marked": 10, "waited": 0, "unmarked": 50, "at_least": False}
    (row,) = (r for r in (await agent_usage(2, 0))["rows"] if r["task"] == "a1")
    assert (row["work_ms"], row["held_ms"], row["unknown_ms"]) == (10_000, 60_000 if alone else 50_000, 0)


@pytest.mark.parametrize("action", ["recover", "cancel"])
@pytest.mark.parametrize("start", [_run, None])
async def test_the_owner_after_a_silent_end_adds_no_work(sqlite_db, on, action, start) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(2))
    await (start(sqlite_db, "a1") if start else _progress(sqlite_db, one, "a1"))
    await _moved(sqlite_db, "a1", claimed=3600, start=3000, progress=3000)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "a1").values(
            lease_until=utc_naive_now() - timedelta(minutes=10)))
    if action == "recover":
        await recovery.recover(room="main", task_id="a1", stop_source="other", stop_ref="x", run_ref="r", effects="нет",
                               residual_risk_ack=True, expected_fencing_token=(await _row(sqlite_db, "a1")).fencing_token)
    else:
        await owner_task_actions.cancel_by_owner(room="main", task_id="a1", reason="не нужно")
    await _run(sqlite_db, "a1", agent="owner", data={"title": "new"})
    spent, effort = await _seconds(sqlite_db, "a1")
    assert set(spent) == {"reserved", "unknown"} and spent["unknown"] == pytest.approx(3000, abs=5)
    assert effort["work_seconds"] is None
    rows = (await agent_usage(2, 0))["rows"]
    # the time after the last sign is not lost: it is shown as unknown
    rows = [row for row in rows if row["task"] == "a1"]
    assert sum(row["unknown_ms"] for row in rows) == pytest.approx(3000e3, abs=5e3)
    assert not any(row["work_ms"] or row["held_ms"] for row in rows)
    assert effort["work_partial"] and effort["holding"]["marked"] is None


async def test_a_card_back_in_the_queue_is_not_in_reserve(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(3))
    await _give_back(sqlite_db, one, "a1")
    assert _names(await _board())["a1"] == "returned"
    async with sqlite_db() as s:
        held = [(await s.get(RoomTaskRow, ("main", key)), "batch") for key in ("a1", "a2")]
        assert await reserved(s, held, utc_naive_now()) == {("main", "a2")}


async def test_the_turn_counts_from_the_first_parking_after_the_card_was_given() -> None:
    at = utc_naive_now()
    given, before, first, last = at, at - HOUR, at + HOUR, at + 2 * HOUR
    assert turn_began(given, [("waiting", before), ("released", before)]) == given
    assert turn_began(given, [("waiting", given)]) == turn_began(given, []) == given
    # an old parking must not hide the one that gave the turn
    assert turn_began(given, [("waiting", before), ("waiting", first), ("waiting", last)]) == first
    assert turn_began(given, [("waiting", given), ("waiting", last)]) == given  # the very moment counts too
    assert turn_began(given, [("waiting", first), ("released", last)]) == last


async def test_silence_of_the_first_card_is_a_problem_only_after_its_turn(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(3, **SAME))
    await _age(sqlite_db, 3 * HOUR, "claimed")

    async def groups():
        view = (await _statements(sqlite_db, "/console/api/stuck"))[1]["areas"]["all"]
        return {g["key"]: g["count"] for g in view["groups"] if g["count"]}

    async def feed():
        now = utc_naive_now()
        items = (await load_tabs(now))["work"]
        stages = await item_stages(items, now)
        return {i.row.task_id: _summary(i, now, None, "work", stages[i.row.room, i.row.task_id])[1]["group"] for i in items}

    board = await _board()
    assert _names(board) == {"a1": "next", "a2": "waiting", "a3": "waiting"}
    assert [board[key].overdue for key in ("a1", "a2", "a3")] == [True, False, False]
    assert await groups() == {"progress": 1, "reserved": 2}
    assert await feed() == {"a1": "stuck", "a2": "waiting", "a3": "waiting"}
    # the first one is given back: the turn of the second has only begun, though it was given three hours ago
    await _give_back(sqlite_db, one, "a1")
    board = await _board()
    assert board["a2"].stage == "next" and not board["a2"].overdue
    assert (await groups())["reserved"] == 2 and (await feed())["a2"] == "waiting"


async def test_hidden_numbers_stay_hidden(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(3, **SAME))
    await _run(sqlite_db, "a3")
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "a1").values(personal=True))
    found = (await _board())["a3"]
    assert (found.stage, found.after, found.after_hidden) == ("active", ["a2"], True)


async def test_stored_samples_count_open_cards_only(sqlite_db, on) -> None:  # noqa: F811
    """Nothing in the history depends on the start, so nothing has to be counted again."""
    from dashboard.console.office_telemetry_samples import record_queue_sample
    from vera_shared.db.models_console import ConsoleStudioItemRow

    await _taken(sqlite_db, *_family(4))
    async with sqlite_db() as s:
        await record_queue_sample(s, "main", utc_naive_now())
        (body,) = await s.scalars(select(ConsoleStudioItemRow.body).where(
            ConsoleStudioItemRow.kind == "office_telemetry_snapshot"))
    assert set(body) == {"at", "inbox", "tasks"} and body["tasks"] == 4


async def test_a_report_of_the_session_and_the_time_of_work_follow_the_same_rule(sqlite_db, on) -> None:  # noqa: F811
    assert _count([{"task_id": "a1", "subagents": 2}, {"task_id": "a2", "subagents": 1}], {"a2"}) == (1, 2)
    await _taken(sqlite_db, *_family(2))
    await _age(sqlite_db, 3 * HOUR, "claimed")
    await _run(sqlite_db, "a1")
    await _age(sqlite_db, HOUR, "metadata_updated")
    now = utc_naive_now()
    async with sqlite_db() as s:
        effort = {key: await task_effort(s, "main", key, now) for key in ("a1", "a2")}
    assert effort["a2"]["work_seconds"] is None and effort["a2"]["performers"] == []
    # the run goes on: its time is in hand, but it is no recorded work yet
    assert effort["a1"]["work_seconds"] is None and effort["a1"]["work_partial"] and effort["a1"]["performers"]
    rows = [row for row in (await agent_usage(2, 0))["rows"] if row["held_ms"]]
    assert {row["task"] for row in rows} == {"a1"} and sum(row["held_ms"] for row in rows) == pytest.approx(3600e3, abs=5e3)
    assert not any(row["work_ms"] for row in rows)


async def test_a_single_card_and_the_queries_are_as_before(sqlite_db, monkeypatch, cold_poll_reads) -> None:
    async def _never(*_args, **_kwargs):
        raise AssertionError("must not run")

    monkeypatch.delenv("OFFICE_PM_BATCHES", raising=False)
    monkeypatch.setattr("vera_shared.office.batch_stages.batch_stages", _never)
    monkeypatch.setattr("dashboard.console.waits.batch_stages", _never)
    await _add(sqlite_db, *_family(2))
    await _ask(await _join("One"))
    counted = {}
    for path in PLAIN:
        await _statements(sqlite_db, "/console/api/" + path)
        counted[path], answer = await _statements(sqlite_db, "/console/api/" + path)
        assert "reserved" not in str(answer) and "выданы" not in str(answer)
    found = await _numbers(sqlite_db)
    assert found["header"] == found["telemetry"] == found["gantt"] == (1, 0) and found["busy"] == (1, 1, 1)
    assert counted == PLAIN


async def test_the_price_of_recorded_work_is_as_before(sqlite_db, monkeypatch) -> None:
    """Counted without recorded work; one query of the card reads the executor's passport, one the cards that wait for it,
    one the questions its holder asked another agent."""
    async def count(paths) -> dict:
        found = {}
        for path in paths:
            await _statements(sqlite_db, "/console/api/" + path)
            found[path] = (await _statements(sqlite_db, "/console/api/" + path))[0]
        return found

    monkeypatch.delenv("OFFICE_PM_BATCHES", raising=False)
    before = {"desktop/gantt": 5, "agent-usage": 3, "tasks/main/a1": 20}
    await _add(sqlite_db, *_family(2))
    one = await _join("One")
    await _ask(one)
    assert await count(before) == before
    used = [{"model": "m", "input_tokens": 5, "output_tokens": 2, "calls": 1, "source": "x"}]
    for state in ("start", "stop"):
        await report_run(room="main", task_id="a1", agent="dot", instance=one, state=state, usage=used,
                         fencing_token=(await _row(sqlite_db, "a1")).fencing_token)
    marked = await count(before)
    assert marked == {**before, "tasks/main/a1": 21}  # the journal is read once, 22 would mean twice


async def test_the_price_of_batches_is_constant(sqlite_db, on, cold_poll_reads) -> None:  # noqa: F811
    async def count() -> dict:
        found = {}
        for path in PLAIN:
            await _statements(sqlite_db, "/console/api/" + path)
            found[path] = (await _statements(sqlite_db, "/console/api/" + path))[0]
        return found

    await _taken(sqlite_db, *_family(2))
    small = await count()
    link = [{"kind": "url", "ref": "https://github.com/o/r/pull/9"}]
    await _taken(sqlite_db, *(_card(f"b{n}", refs=link, paths=[f"b{n}.py"]) for n in range(4)), who="Two")
    many = await count()
    assert all(many[path] <= small[path] for path in PLAIN)
    async with sqlite_db() as s:  # the same cards, taken one by one
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind == "claimed").values(data=None))
    plain = await count()
    assert {path: many[path] - plain[path] for path in PLAIN} == {
        "overview": 2, "agents": 2, "stuck": 2, "office/telemetry": 2, "desktop/gantt": 0}
