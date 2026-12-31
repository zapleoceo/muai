"""A checked CI incident may wait for the actual developer's active source PR."""
from __future__ import annotations

from datetime import timedelta

import pytest
from ci_mail_kit import HELD, KEY, RUN, arrive, ci_env, ci_letter, journal
from ci_path_kit import change, pr_card, settle, world
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import audit
from ingestor_gmail import hub_http
from office_mail_fake import SHA, release_run
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted
from vera_shared.room.source_kind import AGENT, SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


async def incident(monkeypatch, *, pm_hold=False):
    google, _, calls = await world(monkeypatch, "on", run=release_run(RUN))
    await arrive()
    await settle()  # the system creates a CI incident; there was no source card yet
    receipt = await st.find(repo.RECEIPT, "1")
    task, = receipt["task_ids"]
    assert receipt["ci_key"] == f"{KEY}:{SHA}" and not calls
    await pr_card(held=False)
    if pm_hold:
        await change(RoomTaskRow, ("main", "active-pr"), project="Vera")
        async with st.atomic(), st._use() as db:
            assert await office_pm.already_issued(db, await st.require(office_pm.KIND, task))
    else:
        await change(RoomTaskRow, ("main", task), depends_on=["active-pr"],
                     waiting_reason="depends_on=active-pr\nЖдём фактическую работу источника")
    return google, calls, task


@pytest.mark.parametrize("taken", [HELD, {"status": "done"}])
async def test_watcher_marks_only_when_actual_source_is_handled(sqlite_db, monkeypatch, taken):
    google, calls, _ = await incident(monkeypatch)
    await settle()
    assert not calls and not google.writes
    await change(RoomTaskRow, ("main", "active-pr"), **taken)
    for _ in range(3):
        await settle()
    assert len(calls) == len(google.writes) == 1
    row, = await audit()
    assert row.args["result"] == "marked" and "UNREAD" not in google.labels


@pytest.mark.parametrize("changes", [
    {"refs": [{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/999"}]},
    {"status": "cancelled"}, {"status": "blocked"}, {"personal": True},
    {"waiting_decision_owner": "owner"}, {"owner": "dima"},
    {"lease_until": utc_naive_now() - timedelta(minutes=1)},
])
async def test_a_different_or_unsafe_source_does_not_admit(sqlite_db, monkeypatch, changes):
    google, calls, _ = await incident(monkeypatch)
    await change(RoomTaskRow, ("main", "active-pr"), **{**HELD, **changes})
    await settle()
    assert not calls and not google.writes


@pytest.mark.parametrize("kind", ["source_question", "source_pause", "fake_attempt", "duplicate_links"])
async def test_only_exact_service_proof_and_one_source_card(sqlite_db, monkeypatch, kind):
    google, calls, task = await incident(monkeypatch)
    await change(RoomTaskRow, ("main", "active-pr"), **HELD)
    async with get_session() as db:
        if kind == "source_question":
            db.add(RoomTaskQuestionRow(room="main", task_id="active-pr", question="?",
                                      asked_by="author", status="open"))
        elif kind == "source_pause":
            db.add(RoomTaskEventRow(room="main", task_id="active-pr", kind="paused", agent="dot",
                                    source_kind=AGENT, data={"by": "holder"}))
        elif kind == "fake_attempt":
            event = await db.scalar(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == task, RoomTaskEventRow.kind == "ci_failed"))
            event.source_kind = AGENT
        else:
            (await db.get(RoomTaskRow, ("main", task))).depends_on = ["active-pr", "another"]
    await settle()
    assert not calls and not google.writes


async def test_other_attempt_does_not_use_this_incidents_receipt(sqlite_db, monkeypatch):
    _, _, task = await incident(monkeypatch)
    await change(RoomTaskRow, ("main", "active-pr"), **HELD)
    other = KEY.removesuffix(":1") + ":2"
    await journal(tasks=(task,), key=other)
    assert not await admitted(*ci_letter(receipt__ci_key=other, receipt__task_id=task,
                                        receipt__task_ids=[task]))


async def test_second_permission_rechecks_the_sources_lease(sqlite_db, monkeypatch):
    google, _, _ = await incident(monkeypatch)
    await change(RoomTaskRow, ("main", "active-pr"), **HELD)
    read = hub_http._get

    async def slow_read(*args, **kwargs):
        message = await read(*args, **kwargs)
        await change(RoomTaskRow, ("main", "active-pr"), lease_holder=None)
        return message

    monkeypatch.setattr(hub_http, "_get", slow_read)
    await settle()
    assert not google.writes
    row, = await audit()
    assert row.args["result"] == "not_admitted"


@pytest.mark.parametrize("source_proof", ["live_ref", "done_ref", "new_qa_head"])
async def test_watcher_marks_pm_handoff_when_designated_source_is_handled(sqlite_db, monkeypatch, source_proof):
    google, calls, task = await incident(monkeypatch, pm_hold=True)
    await settle()
    assert not calls and not google.writes
    if source_proof == "done_ref":
        await change(RoomTaskRow, ("main", "active-pr"), status="done")
    else:
        await change(RoomTaskRow, ("main", "active-pr"), **HELD)
    if source_proof == "new_qa_head":
        await change(RoomTaskRow, ("main", "active-pr"), refs=[])
        async with get_session() as db:
            failure = await db.scalar(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == task, RoomTaskEventRow.kind == "ci_failed"))
            await record_event(db, room="main", task_id="active-pr", kind="qa_submitted", agent="dot",
                               source_kind=AGENT, data={"project": "Vera", "repo": "muai",
                                                       "pr": failure.data["prs"][0], "sha": "a" * 40})
    letter = ci_letter(receipt__task_id=task, receipt__task_ids=[task])
    assert not await admitted(*letter, exact=True)
    await settle()
    await settle()
    assert len(calls) == len(google.writes) == 1


@pytest.mark.parametrize("changed", ["different_attempt", "untrusted_hold", "review", "private", "owner_pause",
                                    "different_project", "different_pr"])
async def test_pm_handoff_does_not_admit_when_exact_proof_or_safe_source_is_missing(sqlite_db, monkeypatch, changed):
    google, calls, task = await incident(monkeypatch, pm_hold=True)
    await change(RoomTaskRow, ("main", "active-pr"), **HELD)
    if changed in {"private", "different_project", "different_pr"}:
        changes = {"private": {"personal": True}, "different_project": {"project": "AIbroker"},
                   "different_pr": {"refs": [{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/999"}]}}
        await change(RoomTaskRow, ("main", "active-pr"), **changes[changed])
    elif changed == "owner_pause":
        async with get_session() as db:
            await record_event(db, room="main", task_id=task, kind="paused", agent="owner",
                               source_kind="human", data={"by": "owner"})
    else:
        async with get_session() as db:
            hold = await db.scalar(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == task, RoomTaskEventRow.data["action"].as_string() == "ci_source_hold"))
            if changed == "untrusted_hold":
                hold.source_kind = AGENT
            elif changed == "review":
                await record_event(db, room="main", task_id=task, kind="metadata_updated", agent="intake",
                                   source_kind=SERVICE, data={**hold.data, "action": "ci_source_review"})
            else:
                proof = await db.get(RoomTaskEventRow, hold.data["ci_event_id"])
                await record_event(db, room="main", task_id=task, kind="ci_failed", agent="intake",
                                   source_kind=SERVICE, data={**proof.data, "run_attempt": 2})
        if changed == "different_attempt":
            other = KEY.removesuffix(":1") + ":2"
            await journal(tasks=(task,), key=other)
            receipt = {"receipt__task_id": task, "receipt__task_ids": [task]}
            assert not await admitted(*ci_letter(receipt__ci_key=other, **receipt))
            assert await admitted(*ci_letter(receipt__ci_key=f"{KEY}:{SHA}", **receipt))
            return
    await settle()
    assert not calls and not google.writes
