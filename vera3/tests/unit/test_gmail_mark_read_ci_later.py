"""A checked CI letter is read without a holder; one whose card waits for the owner is asked again later."""
from __future__ import annotations

import asyncio

import pytest
from ci_mail_kit import HELD, KEY, RUN, arrive, ci_env
from ci_path_kit import change, pr_card, settle, world
from dashboard.console.inbox import mark_read_later
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from gmail_mark_read_kit import audit
from ingestor_gmail import hub_http
from office_mail_fake import SHA, mail_meta, release_run, run_body
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import mark_read as caller
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
DECIDED = {"waiting_decision_owner": None}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


async def change_card(**values):
    await change(RoomTaskRow, ("main", "active-pr"), **values)


async def results():
    return [row.args["result"] for row in await audit()]


async def unheld(monkeypatch, mode="dry_run"):
    """The failure is recorded on a card that nobody holds."""
    found = await world(monkeypatch, mode)
    await pr_card(held=False)
    await arrive()
    await settle()
    return found


async def waiting(monkeypatch, mode="dry_run"):
    """The card of the failure waits for the owner's decision: the letter stays his."""
    found = await world(monkeypatch, mode)
    await pr_card(held=False)
    await change_card(waiting_decision_owner="owner")
    await arrive()
    await settle()
    return found


async def test_failure_in_the_office_is_read_without_a_holder(sqlite_db, monkeypatch):
    """Read means read: the letter waits neither for a lease nor for the card to be done."""
    google, _, calls = await unheld(monkeypatch, "on")
    assert await results() == ["marked"] and len(calls) == len(google.writes) == 1
    assert "UNREAD" not in google.labels
    for _ in range(3):
        await settle()
    assert len(calls) == 1 and await results() == ["marked"]


async def test_working_branch_failure_without_a_card_is_only_information(sqlite_db, monkeypatch):
    google, _, calls = await world(monkeypatch, "on")
    await arrive()
    await settle()
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["decision"], receipt["ci_reason"], receipt["task_ids"]) == (
        "memory", "branch_without_card", [])
    assert await results() == ["marked"] and len(calls) == 1 and "UNREAD" not in google.labels


async def test_asked_once_when_the_owner_has_decided(sqlite_db, monkeypatch):
    _, _, calls = await waiting(monkeypatch)
    await settle()
    assert not calls and not await results()  # nothing changed: no request, no audit row
    await change_card(**DECIDED)
    for _ in range(3):
        await settle()
    assert await results() == ["would_mark"] and len(calls) == 1


async def test_green_rerun_does_not_replace_the_owners_decision(sqlite_db, monkeypatch):
    _, github, calls = await waiting(monkeypatch)
    seen = github.calls
    github.runs[RUN] = run_body(RUN, "success", attempt=2)
    await settle()
    assert not calls and github.calls == seen


@pytest.mark.parametrize("superseded,run,attempt", [
    (False, RUN, 2),  # the green run itself is started again
    (True, RUN + 1, 2),  # the green run that replaced it is started again
    (True, RUN + 2, 1)])  # the next run of the branch
async def test_settled_letter_does_not_hide_a_later_failure(sqlite_db, monkeypatch, superseded, run, attempt):
    """The answer belongs to one attempt: the next failure has its own letter, key and card."""
    first = release_run(RUN, "failure" if superseded else "success")
    _, github, calls = await world(monkeypatch, "dry_run", run=first)
    if superseded:
        github.newest = release_run(RUN + 1, "success")
    await arrive()
    await settle()
    old = await st.find(repo.RECEIPT, "1")
    assert (old["decision"], old["ci_key"]) == ("memory", f"{KEY}:{SHA}") and await results() == ["would_mark"]

    github.runs[run] = github.newest = release_run(run, attempt=attempt)
    await arrive(2, "def456")
    await change(EventRow, 2, content_text=mail_meta(run)[1])
    await settle()
    new = await st.find(repo.RECEIPT, "2")
    assert (new["decision"], new["ci_key"]) == ("action", f"ci:zapleoceo/muai:{run}:{attempt}:{SHA}")
    assert len(new["task_ids"]) == 1
    # Its card is nobody's yet, and that is enough: the failure is the Office's work now.
    assert len(calls) == 2 and {row.target_id for row in await audit()} == {1, 2}


@pytest.mark.parametrize("field", ["occurred_at", "received_at"])
async def test_too_late_stays_unread(sqlite_db, monkeypatch, field):
    _, _, calls = await waiting(monkeypatch)
    await change(EventRow, 1, **{field: utc_naive_now() - mark_read_later.WINDOW})
    await change_card(**DECIDED)
    assert not await mark_read_later._unanswered()
    await settle()
    assert not calls


async def test_newer_letters_without_a_card_do_not_hide_a_ready_one(sqlite_db, monkeypatch):
    await waiting(monkeypatch)
    monkeypatch.setattr(mark_read_later, "ASKED", 1)
    other = KEY.replace(":19:", ":20:")
    async with get_session() as db:
        db.add(OfficeMailItemRow(key=other, kind="ci", decision="notified", task_ids=["nobody"]))
    for ident in range(2, 6):
        await arrive(ident, f"def45{ident}")
        await st.put(repo.RECEIPT, str(ident), {"decision": "action", "ci_key": other, "task_id": "nobody"})
    await change_card(**DECIDED)
    await settle()
    row, = await audit()
    assert (row.args["event_id"], row.args["result"]) == (1, "would_mark")


async def test_request_that_ends_during_the_read_is_not_doubled(sqlite_db, monkeypatch):
    _, _, calls = await waiting(monkeypatch)
    await change_card(**DECIDED)
    read = mark_read_later._unanswered

    async def slow_read():
        found = await read()
        for task in list(caller._running):
            await task
        return found

    monkeypatch.setattr(mark_read_later, "_unanswered", slow_read)
    caller._start(1)
    await mark_read_later.ask_later()
    assert len(calls) == 1 and not caller._running and await results() == ["would_mark"]


async def test_two_dashboards_leave_one_audit_row(sqlite_db, monkeypatch):
    await waiting(monkeypatch)
    await change_card(**DECIDED)
    scalar = AsyncSession.scalar

    async def slow_scalar(*args, **kwargs):
        found = await scalar(*args, **kwargs)
        await asyncio.sleep(0.02)
        return found

    monkeypatch.setattr(AsyncSession, "scalar", slow_scalar)
    await asyncio.gather(caller._mark(1), caller._mark(1))
    row, = await audit()
    assert (row.args["result"], row.args["tries"], row.target_id) == ("would_mark", 2, 1)


@pytest.mark.parametrize("answer,asked", [
    ("google_unavailable", 3), ("permit_unavailable", 3), ("google_http_503", 3), ("google_http_429", 3), ("google_http_403", 1)])
async def test_temporary_trouble_is_asked_three_times(sqlite_db, monkeypatch, answer, asked):
    _, _, calls = await waiting(monkeypatch)
    await change_card(**DECIDED)

    async def broken(*args, **kwargs):
        raise HTTPException(502, answer)

    monkeypatch.setattr(hub_http, "_get", broken)
    for _ in range(5):
        await settle()
    row, = await audit()
    assert len(calls) == asked and row.args.get("tries", 1) == asked


async def test_temporary_trouble_that_passes(sqlite_db, monkeypatch):
    await waiting(monkeypatch)
    await change_card(**DECIDED)
    read = hub_http._get

    async def broken(*args, **kwargs):
        raise HTTPException(502, "google_unavailable")

    monkeypatch.setattr(hub_http, "_get", broken)
    await settle()
    monkeypatch.setattr(hub_http, "_get", read)
    for _ in range(3):
        await settle()
    assert await results() == ["google_unavailable", "would_mark"]


@pytest.mark.parametrize("late", [
    {"waiting_decision_owner": "owner"}, {"waiting_decision_owner": "dima"}, {"status": "cancelled"},
    {"personal": True}])
async def test_card_changed_right_before_the_write(sqlite_db, monkeypatch, late):
    """The first permit was given; the card changed while Gmail was returning the letter."""
    google, _, _ = await world(monkeypatch, "on")
    await pr_card()
    await arrive()
    read = hub_http._get

    async def slow_read(*args, **kwargs):
        message = await read(*args, **kwargs)
        await change_card(**late)
        return message

    monkeypatch.setattr(hub_http, "_get", slow_read)
    await settle()
    await settle()
    assert await results() == ["not_admitted"] and not google.writes
    monkeypatch.setattr(hub_http, "_get", read)
    await change_card(waiting_decision_owner=None, status="open", personal=False,
                      **HELD)
    await settle()
    assert await results() == ["not_admitted", "marked"] and len(google.writes) == 1


async def test_lost_lease_right_before_the_write_does_not_stop_the_mark(sqlite_db, monkeypatch):
    google, _, _ = await world(monkeypatch, "on")
    await pr_card()
    await arrive()
    read = hub_http._get

    async def slow_read(*args, **kwargs):
        message = await read(*args, **kwargs)
        await change_card(lease_holder=None, lease_until=None)
        return message

    monkeypatch.setattr(hub_http, "_get", slow_read)
    await settle()
    assert await results() == ["marked"] and len(google.writes) == 1
