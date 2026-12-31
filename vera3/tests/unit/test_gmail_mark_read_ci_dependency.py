"""A checked CI incident is the Office's work at once: its letter waits for no source card."""
from __future__ import annotations

import pytest
from ci_mail_kit import KEY, RUN, arrive, ci_env, ci_letter
from ci_path_kit import change, pr_card, settle, world
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import audit
from office_mail_fake import SHA, release_run
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted
from vera_shared.room.source_kind import AGENT
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


async def incident(monkeypatch):
    """The system creates a CI incident; there is no source card and nobody holds anything."""
    google, _, calls = await world(monkeypatch, "on", run=release_run(RUN))
    await arrive()
    await settle()
    receipt = await st.find(repo.RECEIPT, "1")
    task, = receipt["task_ids"]
    assert receipt["ci_key"] == f"{KEY}:{SHA}"
    return google, calls, task


def letter(task):
    return ci_letter(receipt__ci_key=f"{KEY}:{SHA}", receipt__task_id=task, receipt__task_ids=[task])


async def test_opened_incident_is_read_before_anybody_takes_it(sqlite_db, monkeypatch):
    google, calls, task = await incident(monkeypatch)
    assert len(calls) == len(google.writes) == 1 and "UNREAD" not in google.labels
    row, = await audit()
    assert row.args["result"] == "marked"
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", task))
        assert (card.status, card.lease_holder) == ("open", None)
    await settle()
    assert len(calls) == 1


@pytest.mark.parametrize("kind", ["question", "owner_pause", "owner_wait", "cancelled", "personal"])
async def test_incident_that_waits_for_the_owner_is_not_admitted(sqlite_db, monkeypatch, kind):
    _, _, task = await incident(monkeypatch)
    assert await admitted(*letter(task))
    async with get_session() as db:
        if kind == "question":
            db.add(RoomTaskQuestionRow(room="main", task_id=task, question="?",
                                       asked_by="author", status="open"))
        elif kind == "owner_pause":
            await record_event(db, room="main", task_id=task, kind="paused", agent="owner",
                               source_kind="human", data={"by": "owner"})
    changes = {"owner_wait": {"waiting_decision_owner": "owner"}, "cancelled": {"status": "cancelled"},
               "personal": {"personal": True}}
    if kind in changes:
        await change(RoomTaskRow, ("main", task), **changes[kind])
    assert not await admitted(*letter(task))


async def test_holders_pause_and_a_wait_for_another_card_do_not_keep_the_letter(sqlite_db, monkeypatch):
    _, _, task = await incident(monkeypatch)
    await pr_card(held=False)
    await change(RoomTaskRow, ("main", task), depends_on=["active-pr"],
                 waiting_reason="depends_on=active-pr\nЖдём фактическую работу источника")
    async with get_session() as db:
        db.add(RoomTaskEventRow(room="main", task_id=task, kind="paused", agent="dot",
                                source_kind=AGENT, data={"by": "holder"}))
    assert await admitted(*letter(task))
    assert not await admitted(*letter(task), exact=True)


async def test_pm_handoff_to_a_source_card_is_not_an_owners_wait(sqlite_db, monkeypatch):
    _, _, task = await incident(monkeypatch)
    await pr_card(held=False)
    await change(RoomTaskRow, ("main", "active-pr"), project="Vera")
    async with st.atomic(), st._use() as db:
        assert await office_pm.already_issued(db, await st.require(office_pm.KIND, task))
    assert await admitted(*letter(task))
