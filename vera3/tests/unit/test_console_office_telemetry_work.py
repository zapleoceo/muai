"""Work row of the Office Gantt: only runs with a recorded start and end count."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from dashboard.console import office_telemetry
from dashboard.console.financier.tables import runs_table
from dashboard.console.office_telemetry_work import (
    ModelRequest,
    WorkRun,
    broker_runs,
    work_rows,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_department import (
    DepartmentCallRow,
    DepartmentRunRow,
    DepartmentStepRow,
)
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

PATH = "/console/api/office/telemetry"
NOW = datetime(2026, 12, 23, 12, 0)
START = NOW - timedelta(days=1)
MINUTE = 60_000


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def run(start: float, end: float | None, source: str = "office_broker", **extra) -> WorkRun:
    return WorkRun("Агент", source, ago(start), None if end is None else ago(end), **extra)


def test_overlapping_runs_are_counted_once():
    [row] = work_rows([run(60, 40), run(50, 30, "financier"), run(55, 45), run(20, 10)], [], START, NOW)
    assert row["busy_ms"] == 40 * MINUTE  # 30 merged + 10, not the 60 of a plain sum
    assert row["runs"] == 4
    assert [(s["start"][11:16], s["end"][11:16]) for s in row["spans"]] == [
        ("11:00", "11:30"), ("11:40", "11:50")]
    assert row["spans"][0]["sources"] == ["financier", "office_broker"]


def test_unknown_end_is_a_boundary_and_adds_no_time():
    [row] = work_rows([run(60, None)], [], START, NOW)
    assert row["busy_ms"] is None and row["runs"] == 1 and row["unknown"] == 1
    assert row["spans"][0]["end"] is None and row["spans"][0]["state"] == "unknown"
    [mixed] = work_rows([run(60, None), run(30, 20), run(5, 6)], [], START, NOW)
    assert mixed["busy_ms"] == 10 * MINUTE and mixed["unknown"] == 2  # an end before the start proves nothing


def test_the_time_up_to_the_last_observation_is_not_busy_time():
    [row] = work_rows([run(15, None, seen=ago(5))], [], START, NOW)
    assert (row["busy_ms"], row["observed_ms"], row["unknown"]) == (None, 10 * MINUTE, 1)
    assert row["spans"][0]["state"] == "observed" and row["spans"][0]["end"][11:16] == "11:55"
    [stale] = work_rows([run(15, None, seen=ago(20))], [], START, NOW)  # a sign older than the start
    assert (stale["busy_ms"], stale["observed_ms"]) == (None, None)
    assert stale["spans"][0]["state"] == "unknown"


def test_observed_time_covered_by_a_confirmed_run_is_counted_once():
    [row] = work_rows([run(30, None, seen=ago(10)), run(20, 5)], [], START, NOW)
    assert (row["busy_ms"], row["observed_ms"]) == (15 * MINUTE, 10 * MINUTE)
    [inside] = work_rows([run(15, None, seen=ago(5)), run(20, 2)], [], START, NOW)
    assert (inside["busy_ms"], inside["observed_ms"]) == (18 * MINUTE, 0)


def test_a_request_gives_model_time_but_no_interval():
    # Sent at 11:00, five minutes in the queue, 12 seconds of the model: only the 12 seconds are known.
    [row] = work_rows([], [ModelRequest("Агент", ago(60), 12_000)], START, NOW)
    assert (row["busy_ms"], row["observed_ms"], row["runs"]) == (None, None, 0)
    assert (row["model_ms"], row["requests"], row["untimed"]) == (12_000, 1, 0)
    assert row["spans"] == [{"start": "2026-12-23T11:00:00.000+00:00", "end": None, "state": "sent",
                             "sources": ["department"], "model_ms": 12_000}]


def test_parallel_requests_are_summed_apart_from_runs():
    asked = [ModelRequest("Агент", ago(m), ms) for m, ms in [(60, 12_000), (60, 8_000), (50, None), (2000, 5)]]
    [row] = work_rows([run(61, 58)], asked, START, NOW)
    assert (row["busy_ms"], row["model_ms"]) == (3 * MINUTE, 20_000)
    assert (row["requests"], row["untimed"]) == (3, 1)  # the oldest one was sent before the period
    [silent] = work_rows([], [ModelRequest("Агент", ago(5))], START, NOW)
    assert silent["model_ms"] is None and silent["spans"][0]["state"] == "sent"


def test_period_clips_the_total_and_drops_what_did_not_touch_it():
    day = 24 * 60
    [row] = work_rows([run(day + 30, day - 10), run(day + 60, day + 50), run(day + 5, None)], [], START, NOW)
    assert row["busy_ms"] == 10 * MINUTE and row["runs"] == 1 and row["unknown"] == 0
    assert work_rows([], [], START, NOW) == []


def test_runs_shorter_than_a_second_count_but_are_not_drawn():
    brief = WorkRun("Агент", "financier", ago(5), ago(5) + timedelta(milliseconds=200))
    [row] = work_rows([brief], [], START, NOW)
    assert (row["busy_ms"], row["runs"], row["short"], row["spans"]) == (200, 1, 1, [])


def mark(state: str, minutes: float, run_id: int = 1, fence: int = 1, task: str = "T"):
    return SimpleNamespace(task_id=task, at=ago(minutes), agent="broker-claude", fence=fence,
                           state=state, run_id=run_id)


def test_broker_run_ends():
    sign = {("T", 1, "broker-claude"): ago(25)}
    [closed], none = broker_runs([mark("started", 30), mark("settled", 20)], sign)
    assert (closed.end, closed.seen, none) == (ago(20), None, 0)
    [silent], _ = broker_runs([mark("started", 30)], {})
    assert silent.end is None and silent.seen is None
    [alive], _ = broker_runs([mark("started", 30)], sign)
    assert alive.end is None and alive.seen == ago(25)
    # The next holder settles a run left behind long after its real end.
    [late], _ = broker_runs([mark("started", 300), mark("settled", 5, fence=2)], {})
    assert late.end is None and late.seen is None
    assert broker_runs([mark("settled", 5)], sign) == ([], 1)


def test_a_sign_of_life_is_not_given_to_another_run():
    sign = {("T", 1, "broker-claude"): ago(10)}
    runs, _ = broker_runs([mark("started", 30), mark("started", 20, run_id=2)], sign)
    assert [r.seen for r in runs] == [None, None]  # two runs under one fence: whose sign is unknown
    pair, _ = broker_runs([mark("started", 30), mark("started", 20, run_id=2, fence=2)], sign)
    assert [r.seen for r in pair] == [ago(10), None]  # each fence speaks for its own run


def _task(task_id: str, **extra) -> Task:
    return Task(room="main", task_id=task_id, title="raw-title", created_by="vera", status="open",
                created_at=ago(300), updated_at=ago(1), **extra)


def _turn(db_rows: list, key: str, agent: str, state: str, call: str, sent: float, model_ms: int | None,
          *, payload: dict | None = None) -> None:
    job = 100 + len(db_rows)
    db_rows.append(DepartmentRunRow(
        id=key, source="office", kind="brief", external_id=key, agent=agent, state=state, priority="batch",
        rank=2, created_at=ago(200), updated_at=ago(1), started_at=ago(sent), digest="d",
        data={"payload": payload or {}}, actions=[], details={}))
    db_rows.append(DepartmentCallRow(run_id=key, n=0, ticket=key, state=call, job_id=job,
                                     created_at=ago(sent), sent_at=ago(sent), latency_ms=model_ms))
    # Steps carry no job id: the pause after acceptance and the late result must not become an end.
    for n, (minutes, stage, message) in enumerate([
        (sent, "agent", f"Запрос №{job}"), (sent - 1, "agent", "raw-unrelated"), (1, "result", "raw-end")]):
        db_rows.append(DepartmentStepRow(run_id=key, n=n, at=ago(minutes), stage=stage, message=message))


async def seed_work(monkeypatch) -> None:
    """DOT holds a card without runs; a live lease of broker-claude, last seen 25 minutes ago."""
    monkeypatch.setattr(office_telemetry, "utc_naive_now", lambda: NOW)
    tasks = [
        _task("T-dot", lease_holder="dot", fencing_token=1, lease_until=ago(-30)),
        _task("T-run", lease_holder="broker-claude", fencing_token=2, lease_until=ago(-10)),
        _task("T-left", fencing_token=1),
        _task("STP-77", fencing_token=1),
    ]
    events = []
    for task, minutes, kind, agent, fence, state, run_id in [
        ("T-dot", 240, "claimed", "dot", 1, None, None),
        ("T-dot", 100, "heartbeat", "dot", 1, None, None),
        ("T-run", 400, "claimed", "broker-claude", 1, None, None),
        ("T-run", 399, "progress", "broker-claude", 1, "started", 7),
        ("T-run", 330, "progress", "broker-claude", 1, "settled", 7),
        ("T-run", 330, "released", "broker-claude", 1, None, None),
        ("T-run", 40, "claimed", "broker-claude", 2, None, None),
        ("T-run", 39, "progress", "broker-claude", 2, "started", 8),
        ("T-run", 25, "progress", "broker-claude", 2, None, None),
        ("T-run", 5, "heartbeat", "broker-claude", 2, None, None),
        ("T-left", 600, "progress", "broker-codex", 1, "started", 9),
        ("STP-77", 90, "progress", "broker-hidden", 1, "started", 10),
        ("STP-77", 80, "progress", "broker-hidden", 1, "settled", 10),
    ]:
        data = {"broker_run": {"state": state, "run_id": run_id, "card": "raw-card"}} if state else None
        events.append(Event(room="main", task_id=task, at=ago(minutes), kind=kind, agent=agent,
                            fencing_token=fence, data=data,
                            text="broker: raw-tool" if minutes == 25 else "raw-log"))
    turns: list = []
    _turn(turns, "pm-1", "pm", "done", "done", 150, 12_000, payload={"task_id": "T-dot"})
    _turn(turns, "pm-2", "pm", "done", "done", 149, 8_000)
    _turn(turns, "otk-1", "otk", "running", "done", 70, 0)  # no duration came back
    _turn(turns, "otk-2", "otk", "done", "accepted", 50, 9_000)
    _turn(turns, "hidden", "hidden-role", "done", "done", 30, 7_000, payload={"task_id": "STP-77"})
    async with get_session() as db:
        db.add_all(tasks)
        await db.flush()
        db.add_all([*events, *(r for r in turns if isinstance(r, DepartmentRunRow))])
        await db.flush()
        db.add_all([r for r in turns if not isinstance(r, DepartmentRunRow)])
        connection = await db.connection()
        await connection.run_sync(lambda c: runs_table.create(c, checkfirst=True))
        await db.execute(runs_table.insert(), [
            {"kind": "daily", "started_at": ago(m), "finished_at": ago(m) + timedelta(seconds=s),
             "status": "ok", "summary": {}} for m, s in [(200, 120), (190, .1), (180, .1)]])


@pytest.mark.asyncio
async def test_work_row_reads_only_recorded_runs(sqlite_db, monkeypatch):
    await seed_work(monkeypatch)
    async with client(console_app()) as owner:
        reply = await owner.get(PATH)
    data = reply.json()
    rows = {row["agent"]: row for row in data["work"]["agents"]}
    assert set(rows) == {"broker-claude", "broker-codex", "Менеджер проекта", "ОТК", "Финансист"}
    assert "DOT" in {s["agent"] for s in data["leases"]["spans"]}  # a lease alone is not work
    server = rows["broker-claude"]
    assert (server["busy_ms"], server["observed_ms"]) == (69 * MINUTE, 14 * MINUTE)
    assert [s["state"] for s in rows["broker-claude"]["spans"]] == ["confirmed", "observed"]
    assert rows["broker-codex"]["busy_ms"] is None and rows["broker-codex"]["unknown"] == 1
    manager, review = rows["Менеджер проекта"], rows["ОТК"]
    assert (manager["busy_ms"], manager["model_ms"], manager["requests"]) == (None, 20_000, 2)
    assert (review["busy_ms"], review["model_ms"], review["untimed"]) == (None, None, 2)  # no result yet
    assert {s["state"] for s in manager["spans"]} == {"sent"} and all(s["end"] is None for s in manager["spans"])
    assert rows["Финансист"]["runs"] == 3 and len(rows["Финансист"]["spans"]) == 1
    assert data["work"]["missing_starts"] == 0 and data["work"]["truncated"] is False
    assert "raw-" not in reply.text and "hidden" not in reply.text and "STP-77" not in reply.text


@pytest.mark.asyncio
async def test_a_live_lease_does_not_prove_that_the_run_goes_on(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_telemetry, "utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add(_task("T-run", lease_holder="broker-claude", fencing_token=1, lease_until=ago(-10)))
        await db.flush()
        for minutes, kind, state, text in [
            (40, "claimed", None, None), (39, "progress", "started", "broker: прогон 8 записан"),
            (38, "progress", None, "broker: прогон 8 поставлен (agent:code)"),
            (2, "progress", None, "raw-note"), (1, "heartbeat", None, None)]:
            db.add(Event(room="main", task_id="T-run", at=ago(minutes), kind=kind, agent="broker-claude",
                         fencing_token=1, text=text,
                         data={"broker_run": {"state": state, "run_id": 8}} if state else None))
    async with client(console_app()) as owner:
        data = (await owner.get(PATH)).json()
    [row] = data["work"]["agents"]
    assert row["busy_ms"] is None and row["unknown"] == 1
    assert [(s["state"], s["end"]) for s in row["spans"]] == [("unknown", None)]
    assert data["leases"]["spans"][0]["end_kind"] == "observed"


@pytest.mark.asyncio
async def test_no_recorded_runs_gives_no_row_instead_of_zero(sqlite_db):
    async with client(console_app()) as owner:
        work = (await owner.get(PATH)).json()["work"]
    assert work == {"agents": [], "missing_starts": 0, "truncated": False}
