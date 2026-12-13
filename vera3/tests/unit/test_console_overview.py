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
