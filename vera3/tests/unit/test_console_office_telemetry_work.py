"""Work row of the Office Gantt: only runs with a recorded start and end count."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from dashboard.console import office_telemetry
from dashboard.console.department import store
from dashboard.console.financier.tables import runs_table
from dashboard.console.office_telemetry_work import WorkRun, broker_runs, work_rows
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


def run(start: float, end: float | None, source: str = "department", **extra) -> WorkRun:
    return WorkRun("Агент", source, ago(start), None if end is None else ago(end), **extra)


def test_overlapping_runs_are_counted_once():
    [row] = work_rows([run(60, 40), run(50, 30, "financier"), run(55, 45), run(20, 10)], START, NOW)
    assert row["busy_ms"] == 40 * MINUTE  # 30 merged + 10, not the 60 of a plain sum
    assert row["runs"] == 4
    assert [(s["start"][11:16], s["end"][11:16]) for s in row["spans"]] == [
        ("11:00", "11:30"), ("11:40", "11:50")]
    assert row["spans"][0]["sources"] == ["department", "financier"]


def test_unknown_end_is_a_boundary_and_adds_no_time():
    [row] = work_rows([run(60, None)], START, NOW)
    assert row["busy_ms"] is None and row["runs"] == 0 and row["unknown"] == 1
    assert row["spans"][0]["end"] is None and row["spans"][0]["state"] == "unknown"
    [mixed] = work_rows([run(60, None), run(30, 20), run(5, 6)], START, NOW)
    assert mixed["busy_ms"] == 10 * MINUTE and mixed["unknown"] == 2  # an end before the start proves nothing


def test_only_a_run_whose_state_says_so_lasts_until_now():
    [row] = work_rows([run(15, None, running=True)], START, NOW)
    assert row["busy_ms"] == 15 * MINUTE
    assert row["spans"][0]["state"] == "running" and row["spans"][0]["end"][11:16] == "12:00"


def test_period_clips_the_total_and_drops_what_did_not_touch_it():
    day = 24 * 60
    [row] = work_rows([run(day + 30, day - 10), run(day + 60, day + 50), run(day + 5, None)], START, NOW)
    assert row["busy_ms"] == 10 * MINUTE and row["runs"] == 1 and row["unknown"] == 0
    assert work_rows([], START, NOW) == []


def test_runs_shorter_than_a_second_count_but_are_not_drawn():
    brief = WorkRun("Агент", "financier", ago(5), ago(5) + timedelta(milliseconds=200))
    [row] = work_rows([brief], START, NOW)
    assert (row["busy_ms"], row["runs"], row["short"], row["spans"]) == (200, 1, 1, [])


def mark(state: str, minutes: float, run_id: int = 1, fence: int = 1, task: str = "T"):
    return SimpleNamespace(task_id=task, at=ago(minutes), agent="broker-claude", fence=fence,
                           state=state, run_id=run_id)


def test_broker_run_ends():
    held = SimpleNamespace(holder="broker-claude", fence=1, until=NOW + timedelta(minutes=5))
    lost = SimpleNamespace(holder="dot", fence=2, until=NOW + timedelta(minutes=5))

    def one(marks, task):
        return broker_runs(marks, {"T": task}, NOW)

    [closed], none = one([mark("started", 30), mark("settled", 20)], lost)
    assert closed.end == ago(20) and not closed.running and none == 0
    [alive], _ = one([mark("started", 30)], held)
    assert alive.running and alive.end is None
    [gone], _ = one([mark("started", 30)], lost)
    assert not gone.running and gone.end is None
    # The next holder settles a run left behind long after its real end.
    [late], _ = one([mark("started", 300), mark("settled", 5, fence=2)], lost)
    assert late.end is None and not late.running
    assert one([mark("settled", 5)], lost) == ([], 1)


def _task(task_id: str, **extra) -> Task:
    return Task(room="main", task_id=task_id, title="raw-title", created_by="vera", status="open",
                created_at=ago(300), updated_at=ago(1), **extra)


def _turn(db_rows: list, key: str, agent: str, state: str, call: str, sent: float, answered: float | None,
          *, payload: dict | None = None, after: str = "raw-answer") -> None:
    job = 100 + len(db_rows)
    db_rows.append(DepartmentRunRow(
        id=key, source="office", kind="brief", external_id=key, agent=agent, state=state, priority="batch",
        rank=2, created_at=ago(200), updated_at=ago(1), started_at=ago(sent), digest="d",
        data={"payload": payload or {}}, actions=[], details={}))
    db_rows.append(DepartmentCallRow(run_id=key, n=0, ticket=key, state=call, job_id=job,
                                     created_at=ago(sent), sent_at=ago(sent), latency_ms=1))
    db_rows.append(DepartmentStepRow(run_id=key, n=0, at=ago(sent), stage="agent",
                                     message=f"{store.ACCEPTED}{job}"))
    if answered is not None:
        db_rows.append(DepartmentStepRow(run_id=key, n=1, at=ago(answered), stage="agent", message=after))
        # A pause before the next attempt keeps the event open; it is not work.
        db_rows.append(DepartmentStepRow(run_id=key, n=2, at=ago(1), stage="result", message="raw-end"))


async def seed_work(monkeypatch) -> None:
    """One agent of each kind: owner without runs, server runs, model turns, financier passes."""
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
        ("T-left", 600, "progress", "broker-codex", 1, "started", 9),
        ("STP-77", 90, "progress", "broker-hidden", 1, "started", 10),
        ("STP-77", 80, "progress", "broker-hidden", 1, "settled", 10),
    ]:
        data = {"broker_run": {"state": state, "run_id": run_id, "card": "raw-card"}} if state else None
        events.append(Event(room="main", task_id=task, at=ago(minutes), kind=kind, agent=agent,
                            fencing_token=fence, text="raw-log", data=data))
    turns: list = []
    _turn(turns, "pm-1", "pm", "done", "done", 150, 147, payload={"task_id": "T-dot"})
    _turn(turns, "pm-2", "pm", "done", "done", 149, 145)
    _turn(turns, "otk-1", "otk", "failed", "unconfirmed", 70, 60)
    _turn(turns, "otk-2", "otk", "done", "done", 50, 40, after=store.RESULT_DELAYED)
    _turn(turns, "hidden", "hidden-role", "done", "done", 30, 20, payload={"task_id": "STP-77"})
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
    assert rows["broker-claude"]["busy_ms"] == (69 + 39) * MINUTE
    assert [s["state"] for s in rows["broker-claude"]["spans"]] == ["confirmed", "running"]
    assert rows["broker-codex"]["busy_ms"] is None and rows["broker-codex"]["unknown"] == 1
    assert rows["Менеджер проекта"]["busy_ms"] == 5 * MINUTE  # two turns overlap, the later pause is out
    assert rows["ОТК"]["busy_ms"] is None and rows["ОТК"]["unknown"] == 2
    assert rows["Финансист"]["runs"] == 3 and len(rows["Финансист"]["spans"]) == 1
    assert data["work"]["missing_starts"] == 0 and data["work"]["truncated"] is False
    assert "raw-" not in reply.text and "hidden" not in reply.text and "STP-77" not in reply.text


@pytest.mark.asyncio
async def test_no_recorded_runs_gives_no_row_instead_of_zero(sqlite_db):
    async with client(console_app()) as owner:
        work = (await owner.get(PATH)).json()["work"]
    assert work == {"agents": [], "missing_starts": 0, "truncated": False}
