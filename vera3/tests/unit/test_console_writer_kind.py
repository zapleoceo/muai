"""Исполнители пульта по роду автора (076); имя решает только у строк без рода."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import overview_repo
from dashboard.console.overview import executors
from dashboard.console.overview_contracts import ActiveTask
from dashboard.console.writer_kind import is_executor
from vera_shared.room import tasks
from vera_shared.room.source_kind import writing_as
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

NOW = datetime(2026, 12, 13, 12, 0)
TASK = ActiveTask(room="main", task_id="T-1", title="Задача")


def test_explicit_kind_wins_and_name_fallback_covers_only_legacy_rows():
    assert not is_executor("ci-runner", "test")
    assert not is_executor("ops", "service")
    assert is_executor("e2e-legacy-name", "agent")
    assert is_executor("anna", "human")
    assert not is_executor("owner", "human")
    assert not is_executor("e2e-script", None)
    assert not is_executor("Watchdog-office", None)
    assert not is_executor("smoke", None)
    assert is_executor("smokey", None) and is_executor("e2eagent", None)


def test_executors_drop_service_and_test_writers_even_when_busy():
    seen = {"claude": NOW, "ci": NOW, "vera": NOW, "e2e-old": NOW}
    kinds = {"claude": "agent", "ci": "test", "vera": "service"}
    people = executors([("claude", TASK), ("vera", TASK)], [("ci", NOW)], seen, NOW, kinds)
    assert [(e.agent, e.state) for e in people] == [("claude", "busy")]


@pytest.mark.asyncio
async def test_writer_kinds_take_the_latest_explicit_kind(sqlite_db):
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="T", kind="progress", agent="legacy")
        await record_event(s, room="main", task_id="T", kind="progress", agent="bot",
                           source_kind="agent")
        await record_event(s, room="main", task_id="T", kind="progress", agent="bot",
                           source_kind="test")
    async with sqlite_db() as s:
        kinds = await overview_repo.writer_kinds(s, utc_naive_now() - timedelta(days=1))
    assert kinds == {"bot": "test"}


@pytest.mark.asyncio
async def test_console_hides_test_lease_holders(sqlite_db):
    await tasks.claim(room="main", task_id="T-real", agent="claude", lease_seconds=900)
    with writing_as("test"):
        await tasks.claim(room="main", task_id="T-probe", agent="probe", lease_seconds=900)
    async with client(console_app()) as c:
        holders = (await c.get("/console/api/executors")).json()["holders"]
        people = (await c.get("/console/api/overview")).json()["executors"]
    assert [h["agent"] for h in holders] == ["claude"]
    assert [p["agent"] for p in people] == ["claude"]
