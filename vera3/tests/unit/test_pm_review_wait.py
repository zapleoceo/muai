"""Reminders about a submitted SHA with the hourly reviewer and with the engine role."""
from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.attention import Attention
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SHA = "a" * 40


async def _submitted(kind="qa_submitted", **data):
    await tasks.claim(room="main", task_id="t", agent="claude", lease_seconds=36000)
    await _event(kind, "claude" if kind == "qa_submitted" else "office-qa", sha=SHA, **data)


async def _event(kind, agent, **data):
    async with get_session() as db:
        await record_event(db, room="main", task_id="t", kind=kind, agent=agent, fencing_token=1, data=data, text="x")


async def _due(minutes):
    """Is a reminder due so many minutes after the last stage."""
    async with get_session() as db:
        row = await db.scalar(select(RoomTaskRow))
        prior = (await pm._signals(db, "main", ["t"]))["t"]
        now = prior["stage_at"] + timedelta(minutes=minutes)
        return pm._due(row, Attention("in_progress", "", None, None, None), prior, now) is not None


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setenv("OFFICE_QA_ENGINE", "1")


async def test_without_the_engine_the_hourly_rule_stays(sqlite_db, monkeypatch):
    monkeypatch.delenv("OFFICE_QA_ENGINE", raising=False)
    await _submitted()
    await _event("ci_failed", "office-qa", sha=SHA)
    assert not await _due(14) and await _due(76)


async def test_a_running_ci_is_not_reminded(sqlite_db, engine):
    await _submitted()
    assert not await _due(80) and await _due(91)


async def test_a_red_ci_waits_for_the_developer(sqlite_db, engine):
    await _submitted()
    await _event("ci_failed", "office-qa", sha=SHA)
    assert not await _due(300)
    async with get_session() as db:
        prior = (await pm._signals(db, "main", ["t"]))["t"]
    assert "зелёный CI" in pm.pm_review_wait.step(prior)


@pytest.mark.parametrize("agent,sha", [("office-qa", "b" * 40), ("ci", SHA)])
async def test_only_the_note_about_this_sha_counts(sqlite_db, engine, agent, sha):
    await _submitted()
    await _event("ci_failed", agent, sha=sha)
    assert await _due(91)


async def test_a_running_review_of_the_engine_gets_its_whole_lease(sqlite_db, engine):
    await _submitted("qa_running", run="event-1")
    assert not await _due(80) and await _due(91)


async def test_a_review_started_by_the_old_worker_keeps_its_deadline(sqlite_db, engine):
    await _submitted("qa_running", job=5)
    assert await _due(16)


async def test_red_ci_with_an_expired_lease_is_reminded_with_the_real_reason(sqlite_db, engine):
    await _submitted()
    await _event("ci_failed", "office-qa", sha=SHA)
    now = utc_naive_now()
    async with get_session() as db:
        row = await db.scalar(select(RoomTaskRow))
        prior = (await pm._signals(db, "main", ["t"]))["t"]
        assert pm._due(row, Attention("lease_expired", "", now, None, None), prior, now + timedelta(minutes=1))
