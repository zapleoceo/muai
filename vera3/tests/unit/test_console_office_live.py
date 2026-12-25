"""Границы суточного окна и приоритет свежих закрытий на доске."""
from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.overview import flow
from vera_shared.db.models_room import RoomTaskRow

NOW = datetime(2026, 12, 15, 12, 37)


def test_flow_includes_both_partial_hours_and_ignores_outside_events():
    start = NOW - timedelta(days=1)
    times = [start - timedelta(seconds=1), start, NOW, NOW + timedelta(seconds=1)]
    hours = flow(times, times, NOW)
    assert hours[0].hour == start.replace(minute=0)
    assert hours[0].done == hours[-1].done == 1
    assert sum(h.created for h in hours) == sum(h.done for h in hours) == 2


@pytest.mark.asyncio
async def test_older_priority_and_cancelled_archive_cannot_hide_fresh_done(sqlite_db, monkeypatch):
    monkeypatch.setattr("dashboard.console.queue_view.utc_naive_now", lambda: NOW)
    monkeypatch.setattr("dashboard.console.queue_view.DONE_LIMIT", 1)
    async with sqlite_db() as db:
        for key, status, age, priority in [
            ("old", "done", 25, 0), ("cancel", "cancelled", 0, 0), ("future", "done", -1, 0),
            ("today", "done", 1, 2), ("earlier", "done", 3, 1),
        ]:
            db.add(RoomTaskRow(room="main", task_id=key, created_by="dot", status=status,
                               updated_at=NOW - timedelta(hours=age), priority=priority))
    async with client(console_app()) as c:
        data = (await c.get("/console/api/queue?tab=done")).json()
    assert data["done_day"]["all"] == 2
    assert [row["task_id"] for row in data["items"]] == ["today"]


@pytest.mark.asyncio
async def test_project_counts_and_rows_use_full_window_before_limits(sqlite_db, monkeypatch):
    monkeypatch.setattr("dashboard.console.queue_view.utc_naive_now", lambda: NOW)
    async with sqlite_db() as db:
        db.add_all(RoomTaskRow(room="main", task_id=f"new-{n}", created_by="dot",
                               project="Other", status="done", updated_at=NOW) for n in range(501))
        for key, project, status, hours in [
            ("p", "A & B", "done", 2), ("STEP-1", "A & B", "done", 3),
            ("old", "A & B", "done", 25), ("cancel", "A & B", "cancelled", 1),
            ("none", None, "done", 1),
        ]:
            db.add(RoomTaskRow(room="main", task_id=key, created_by="dot", project=project,
                               status=status, updated_at=NOW - timedelta(hours=hours)))
    async with client(console_app()) as c:
        url = "/console/api/queue?tab=done"
        data = (await c.get(url)).json()
        project = (await c.get(url, params={"tab": "done", "project": "A & B"})).json()
        work = (await c.get(url, params={"tab": "done", "project": "A & B", "area": "work"})).json()
        none = (await c.get(url + "&project=")).json()
        board = (await c.get("/console/api/queue/board")).json()
    assert len(data["items"]) == 100
    assert data["done_projects"]["all"] == {"Other": 501, "A & B": 2, "": 1}
    assert data["done_projects"]["work"] == {"A & B": 1}
    assert data["done_projects"]["personal"] == {"Other": 501, "A & B": 1, "": 1}
    assert [i["task_id"] for i in project["items"] if i["closed_24h"]] == ["p", "STEP-1"]
    assert work["done_day"] == {"all": 1, "work": 1, "personal": 0}
    assert [i["task_id"] for i in work["items"]] == ["STEP-1"]
    assert [i["task_id"] for i in none["items"]] == ["none"]
    assert board["items"] == []
    assert board["completed_count"] == 505
    assert board["done_projects"] == data["done_projects"]


@pytest.mark.asyncio
async def test_completed_pages_keep_all_tied_rows_without_cancelled(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(RoomTaskRow(room="main", task_id=f"done-{n:02}", created_by="dot",
                               status="done", updated_at=NOW) for n in range(51))
        db.add(RoomTaskRow(room="main", task_id="cancelled", created_by="dot", status="cancelled", updated_at=NOW))

    seen = []
    before = None
    async with client(console_app()) as c:
        for size in (25, 25, 1):
            params = {"before": before} if before is not None else {}
            page = (await c.get("/console/api/queue/completed", params=params)).json()
            assert len(page["items"]) == size
            seen.extend(item["task_id"] for item in page["items"])
            before = page["next"]
        malformed = await c.get("/console/api/queue/completed", params={"before": "not/a/page"})
    assert before is None
    assert malformed.status_code == 422
    assert seen == [f"done-{n:02}" for n in range(51)]


@pytest.mark.asyncio
async def test_active_tab_includes_both_owner_and_work_in_one_read(sqlite_db, monkeypatch):
    from console_kit import seed_tasks
    from dashboard.console import queue_view

    await seed_tasks()
    original = queue_view.load_queue
    calls = []

    async def tabs(now, **filters):
        calls.append(now)
        return await original(now, **filters)

    monkeypatch.setattr(queue_view, "load_queue", tabs)
    async with client(console_app()) as c:
        data = (await c.get("/console/api/queue?tab=active")).json()
    assert len(calls) == 1
    assert data["tab"] == "active"
    assert data["counts"] == {"me": 1, "work": 1, "done": 0}
    assert [i["task_id"] for i in data["items"]] == ["T-held", "T-free"]
