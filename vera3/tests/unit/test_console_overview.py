"""Сводка пульта: поток по часам, SLA по дням, исполнители — чистые функции и эндпоинт."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console.overview import HOURS, SLA_DAYS, executors, flow, sla_days
from dashboard.console.overview_contracts import ActiveTask

NOW = datetime(2026, 12, 12, 12, 30)
TASK = ActiveTask(room="main", task_id="T-1", title="Задача")


def test_flow_buckets_created_and_done_by_hour_for_a_day():
    hours = flow([NOW, NOW - timedelta(minutes=20), NOW - timedelta(hours=30)],
                 [NOW - timedelta(hours=2)], NOW)
    assert len(hours) == HOURS
    assert hours[-1].hour == datetime(2026, 12, 12, 12) and hours[-1].created == 2
    assert hours[-3].done == 1
    assert sum(h.created for h in hours) == 2


def test_sla_days_count_claims_within_target_and_skip_fresh_unclaimed():
    day = datetime(2026, 12, 11, 9)
    days = sla_days([(day, day + timedelta(seconds=5)), (day, day + timedelta(minutes=5)),
                     (day, None), (NOW - timedelta(seconds=3), None)], NOW)
    assert len(days) == SLA_DAYS
    by_day = {d.day: d for d in days}
    assert by_day[datetime(2026, 12, 11)].claimed == 2
    assert (by_day[datetime(2026, 12, 11)].total, by_day[datetime(2026, 12, 11)].within) == (3, 1)
    assert by_day[datetime(2026, 12, 12)].total == 0


def test_executors_are_busy_online_or_offline_and_skip_service_senders():
    seen = {"claude": NOW, "dot": NOW - timedelta(minutes=5), "codex": NOW - timedelta(hours=3),
            "owner": NOW, "system": NOW, "e2e-script": NOW - timedelta(hours=2),
            "smoke-console": NOW, "watchdog": NOW, "Watchdog-office": NOW,
            "smokey": NOW - timedelta(hours=1), "e2eagent": NOW - timedelta(hours=1)}
    done = [("dot", NOW - timedelta(days=1)), ("dot", NOW - timedelta(days=2)),
            ("codex", NOW - timedelta(days=10)), (None, NOW), ("e2e-script", NOW)]
    people = executors([("claude", TASK), ("smoke-console", TASK)], done, seen, NOW)
    assert [(e.agent, e.state, e.done_7d) for e in people] == [
        ("claude", "busy", 0), ("dot", "online", 2), ("codex", "offline", 0),
        ("e2eagent", "offline", 0), ("smokey", "offline", 0)]
    assert people[0].tasks == [TASK]


@pytest.mark.asyncio
async def test_overview_endpoint_shows_the_holder_and_todays_flow(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
    async with client(console_app(), signed_in=False) as c:
        anonymous = await c.get("/console/api/overview")
    assert anonymous.status_code == 401
    assert sum(h["created"] for h in data["flow"]) == 2
    claude = next(e for e in data["executors"] if e["agent"] == "claude")
    assert claude["state"] == "busy" and claude["tasks"][0]["task_id"] == "T-held"
    assert len(data["sla_days"]) == SLA_DAYS


@pytest.mark.asyncio
async def test_shared_principal_discovers_message_only_session_and_assignments(sqlite_db):
    from vera_shared.room import messages, tasks
    from vera_shared.room.task_events import record_event

    await tasks.claim(room="main", task_id="T-live", agent="dot", lease_seconds=900, session="Acer")
    await tasks.update(room="main", task_id="T-live", agent="dot", fencing_token=1, responsible="Cloud")
    await tasks.open_task(room="main", task_id="T-free", agent="duet", title="Free",
                          paths=None, responsible="duet")
    await messages.post_message(room="main", message_id="cloud", from_agent="dot",
                                from_session="Cloud", body="private body")
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="T-past", kind="done",
                           agent="dot", session="Acer")
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
        queue = (await c.get("/console/api/queue?tab=work")).json()
    people = {(p["agent"], p["session"]): p for p in data["executors"]}
    acer, cloud, dot = (people["dot", k] for k in ("Acer", "Cloud", None))
    assert acer["online"] and acer["state"] == "busy" and acer["done_7d"] == 1
    assert [t["task_id"] for t in acer["tasks"]] == ["T-live"]
    assert not dot["tasks"] and not dot["done_7d"]
    assert cloud["online"] and not cloud["tasks"] and not cloud["done_7d"]
    assert [t["task_id"] for t in cloud["assigned"]] == ["T-live"]
    assert [t["task_id"] for t in people["duet", None]["assigned"]] == ["T-free"]
    assert "private body" not in str(data)
    live = next(t for t in queue["items"] if t["task_id"] == "T-live")
    assert live["responsible"] == "Cloud" and live["holder"]["session"] == "Acer"


def test_lease_does_not_imply_online_and_ambiguous_labels_do_not_invent_people():
    seen = {("a", "one"): NOW - timedelta(hours=1), ("b", "one"): NOW}
    people = executors([(("a", "one"), TASK)], [], seen, NOW, assignments=[
        TASK.model_copy(update={"responsible": "one"}), TASK.model_copy(update={"responsible": "unknown"})])
    assert len(people) == 2
    assert people[0].state == "busy" and not people[0].online
    assert all(not person.assigned for person in people)


@pytest.mark.asyncio
async def test_named_dot_is_not_a_sessionless_event_or_another_pm(sqlite_db):
    from vera_shared.room import messages, tasks
    from vera_shared.room.task_events import record_event

    await tasks.claim(room="main", task_id="lease", agent="dot", session="Fixture_Local", lease_seconds=600)
    await tasks.update(room="main", task_id="lease", agent="dot", fencing_token=1, responsible="DOT")
    for session in ("Dot", "Fixture_Remote"):
        await messages.post_message(room="main", message_id=session, from_agent="dot",
                                    from_session=session, body="synthetic")
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="old", kind="done", agent="dot", session=None)
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
    people = {p["session"]: p for p in data["executors"] if p["agent"] == "dot"}
    assert set(people) == {None, "Dot", "Fixture_Local", "Fixture_Remote"}
    assert people[None]["done_7d"] == 1 and people["Dot"]["done_7d"] == 0
    assert [k for k, p in people.items() if p["tasks"]] == ["Fixture_Local"]
    assert [k for k, p in people.items() if p["assigned"]] == ["Dot"]
    assert people["Dot"]["assigned"][0]["task_id"] == "lease"


@pytest.mark.asyncio
async def test_active_task_behind_500_newer_closures_remains_in_queue(sqlite_db, monkeypatch):
    from vera_shared.db.models_room import RoomTaskRow

    monkeypatch.setattr("dashboard.console.queue_view.utc_naive_now", lambda: NOW)
    monkeypatch.setattr("dashboard.tasks_repo.CLOSED_LIMIT", 500)
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="active", created_by="dot", status="open",
                           updated_at=NOW - timedelta(days=7)))
        db.add_all(RoomTaskRow(room="main", task_id=f"closed-{i}", created_by="dot",
                                   project="IT STEP" if i < 251 else "Fixture",
                                   status="done", updated_at=NOW) for i in range(501))
        db.add(RoomTaskRow(room="main", task_id="old-done", created_by="dot", status="done",
                           updated_at=NOW - timedelta(hours=25)))
    async with client(console_app()) as c:
        queue = (await c.get("/console/api/queue?tab=work")).json()
        archive = (await c.get("/console/api/queue?tab=done")).json()
        work = (await c.get("/console/api/queue?tab=done&area=work")).json()
    assert queue["done_day"] == {"all": 501, "work": 251, "personal": 250}
    assert work["done_day"] == {"all": 251, "work": 251, "personal": 0}
    assert len(archive["items"]) == 100
    assert [item["task_id"] for item in queue["items"]] == ["active"]
    assert queue["counts"] == {"work": 1, "me": 0, "done": 500}
