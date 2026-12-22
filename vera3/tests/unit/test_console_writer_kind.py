"""Исполнители пульта по роду автора (079); имя решает только у строк без рода."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import overview_repo
from dashboard.console.overview import executors
from dashboard.console.overview_contracts import ActiveTask
from dashboard.console.writer_kind import is_executor
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.source_kind import writing_as
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

NOW = datetime(2026, 12, 13, 12, 0)
TASK = ActiveTask(room="main", task_id="T-1", title="Задача")


def test_explicit_kinds_win_and_name_fallback_covers_only_legacy_rows():
    assert not is_executor("ci-runner", frozenset({"test"}))
    assert not is_executor("ops", frozenset({"service", "test"}))
    assert is_executor("e2e-legacy-name", frozenset({"agent"}))
    assert is_executor("anna", frozenset({"human"}))
    assert not is_executor("owner", frozenset({"human"}))
    assert not is_executor("e2e-script", None) and not is_executor("e2e-script", frozenset())
    assert not is_executor("Watchdog-office", None)
    assert not is_executor("smoke", None)
    assert is_executor("smokey", None) and is_executor("e2eagent", None)


def test_one_real_run_keeps_a_mostly_service_principal_an_executor():
    assert is_executor("vera", frozenset({"service", "agent"}))
    assert is_executor("vera", frozenset({"test", "human"}))


def test_executors_drop_only_all_service_or_test_writers_even_when_busy():
    seen = {"claude": NOW, "ci": NOW, "vera": NOW, "mixed": NOW, "e2e-old": NOW}
    kinds = {"claude": frozenset({"agent"}), "ci": frozenset({"test"}),
             "vera": frozenset({"service"}), "mixed": frozenset({"service", "agent"})}
    people = executors([("claude", TASK), ("vera", TASK), ("mixed", TASK)], [("ci", NOW)],
                       seen, NOW, kinds)
    assert [(e.agent, e.state) for e in people] == [("claude", "busy"), ("mixed", "busy")]


@pytest.mark.asyncio
async def test_writer_kinds_collect_every_explicit_kind(sqlite_db):
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="T", kind="progress", agent="legacy")
        await record_event(s, room="main", task_id="T", kind="progress", agent="bot",
                           source_kind="agent")
        await record_event(s, room="main", task_id="T", kind="progress", agent="bot",
                           source_kind="test")
        await record_event(s, room="main", task_id="T", kind="progress", agent="ci",
                           source_kind="test")
    async with sqlite_db() as s:
        kinds = await overview_repo.writer_kinds(s, utc_naive_now() - timedelta(days=1))
    assert kinds == {"bot": frozenset({"agent", "test"}), "ci": frozenset({"test"})}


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


@pytest.mark.asyncio
async def test_console_keeps_a_holder_with_service_and_real_events(sqlite_db):
    with writing_as("service"):
        await tasks.open_task(room="main", task_id="T-svc", agent="vera", title=None,
                              paths=None)
    with writing_as("agent"):
        await tasks.claim(room="main", task_id="T-run", agent="vera", lease_seconds=900)
    async with client(console_app()) as c:
        holders = (await c.get("/console/api/executors")).json()["holders"]
        people = (await c.get("/console/api/overview")).json()["executors"]
    assert [h["agent"] for h in holders] == ["vera"]
    assert [p["agent"] for p in people] == ["vera"]


@pytest.mark.asyncio
async def test_last_seen_counts_renewals_without_events(sqlite_db):
    await tasks.claim(room="main", task_id="T", agent="claude", session="desk",
                      lease_seconds=900)
    later = utc_naive_now() + timedelta(minutes=5)
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "T"))).holder_seen_at = later
    async with sqlite_db() as s:
        seen = await overview_repo.last_seen(s, later - timedelta(minutes=1))
    assert seen == {("claude", "desk"): later}
