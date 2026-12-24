"""The separate rule for GitHub "run failed" letters, each condition in both directions."""
from __future__ import annotations

from datetime import timedelta

import pytest
from ci_mail_kit import CARD, KEY, RUN, card, ci_env, ci_letter, journal
from dashboard.console.inbox.mark_read_ci import admitted
from dashboard.console.inbox.mark_read_gate import may_mark_read
from gmail_letter import letter
from office_mail_fake import REPO
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskQuestionRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
QUIET = {"receipt__decision": "memory", "receipt__task_id": None, "receipt__task_ids": []}
LINK = f"https://github.com/{REPO}/actions/runs/{RUN}"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


@pytest.mark.parametrize("decision", ["notified", "card_opened"])
@pytest.mark.parametrize("status", ["open", "in_progress", "blocked", "done"])
async def test_failure_with_a_card_is_admitted(sqlite_db, decision, status):
    await card(status=status)
    await journal(decision)
    assert await admitted(*ci_letter())
    assert await admitted(*ci_letter(content=f"{LINK} {LINK}/attempts/1"))


@pytest.mark.parametrize("reason,expected", [
    ("succeeded", True), ("not_failure", False), ("superseded_by_green", True),
    ("pending", False), ("run_unavailable", False), ("jira_only", False), (None, False)])
async def test_only_a_checked_harmless_run_needs_no_card(sqlite_db, reason, expected):
    await journal("ignored", reason, ())
    assert await admitted(*ci_letter(**QUIET)) is expected


@pytest.mark.parametrize("changes", [
    {"account": "other@example.test"},
    {"status": "pending"},
    {"project": "itstep"},
    {"meta__direction": "sent"},
    {"meta__attachment_names": ["a.pdf"]},
    {"meta__from": "GitHub <notifications@github.com.evil.test>"},
    {"meta__from": '"notifications@github.com" <x@evil.test>'},
    {"meta__subject": f"Re: [{REPO}] PR run failed: CI"},
    {"meta__subject": f"[{REPO}] Run cancelled: CI"},
    {"meta__subject": "[stranger/muai] Run failed: CI"},
    *({"meta__subject": f"[{REPO}] Run failed: {title}"} for title in (
        "CI - main (Issue #7)", "CI - main (abcdef1) (Issue #7)", "CI - main (abcdef1) (PR #7)",
        "CI - main (abcdef1) (Discussion #7)", "CI - main (abcdef1) - v1.0", "CI - main", "(abcdef1)")),
    {"content": ""},
    {"content": "no link"},
    {"content": " ".join([LINK, *(f"https://github.com/{REPO}/actions/runs/{n}" for n in range(20, 60))])},
    {"content": f"{LINK} https://github.com/stranger/x/actions/runs/{RUN}"},
    {"content": f"{LINK}/attempts/2"},
    {"content": f"{LINK}/attempts/1 {LINK}/attempts/2"},
    {"receipt__ci_key": None},
    {"receipt__ci_key": f"ci:{REPO}:20:1"},
    {"receipt__ci_key": f"ci-unverified:{REPO}:{RUN}"},
    {"receipt__ci_key": KEY + "1"},
    {"receipt__decision": "pending"},
    {"receipt__decision": "memory"},
    {"receipt__task_id": None},
    {"receipt__task_id": "another"},
    {"receipt__task_ids": ["another"]},
    {"receipt__task_ids": None},
    {"receipt__reaction": "ask"},
    {"receipt__review": True},
    {"receipt__question": "?"},
    {"receipt__clarification": True},
    {"receipt__security": {"system": "x"}},
    {"receipt__fallback": "TimeoutError"},
    {"receipt__dispatcher_reaction": "needs_owner"},
])
async def test_doubt_keeps_a_ci_letter_unread(sqlite_db, changes):
    await card()
    await journal()
    assert not await admitted(*ci_letter(**changes))


async def test_repository_outside_the_office_is_refused(sqlite_db, monkeypatch):
    await card()
    await journal()
    monkeypatch.setenv("OFFICE_MAIL_REPOS", "zapleoceo/sim")
    assert not await admitted(*ci_letter())


@pytest.mark.parametrize("journaled", [
    None, {"decision": "would_notify"}, {"decision": "ignored", "reason": "succeeded"},
    {"tasks": ("another",)}, {"key": KEY + "0"}])
async def test_receipt_alone_is_not_proof(sqlite_db, journaled):
    await card()
    if journaled:
        await journal(**journaled)
    assert not await admitted(*ci_letter())
    assert not await admitted(ci_letter()[0], None)


@pytest.mark.parametrize("changes", [
    {"status": "cancelled"}, {"responsible": "owner"}, {"lease_holder": "owner"},
    {"waiting_decision_owner": "owner"},
    {"waiting_decision_owner": "dima"}, {"waiting_decision_owner": " Dima "}, {"responsible": "dima"},
    {"pending_handoff_to": "dima"}, {"owner": "owner"}, {"personal": True}, {"project": "personal"},
    {"recovery_hold": True}])
async def test_card_that_waits_for_the_owner(sqlite_db, changes):
    await card(**changes)
    await journal()
    assert not await admitted(*ci_letter())


async def test_every_linked_card_is_checked(sqlite_db):
    await card()
    await journal(tasks=(CARD, "second"))
    both = ci_letter(receipt__task_ids=[CARD, "second"])
    assert not await admitted(*both)
    await card("second")
    assert await admitted(*both)
    async with get_session() as db:
        db.add(RoomTaskQuestionRow(room="main", task_id="second", question="?",
                                   asked_by="author", status="open"))
    assert not await admitted(*both)


async def test_general_rule_still_refuses_a_ci_text():
    assert not may_mark_read(*letter(content="Jobs: build failed"))


@pytest.mark.parametrize("status", ["open", "in_progress", "blocked"])
@pytest.mark.parametrize("held,expected", [
    ({}, False), ({"responsible": "Server_Dispatcher"}, False), ({"responsible": " "}, False),
    ({"responsible": "author"}, True),
    ({"lease_holder": "dot", "lease_until": utc_naive_now() + timedelta(hours=1)}, True),
    ({"lease_holder": "dot", "lease_until": utc_naive_now() - timedelta(minutes=1)}, False),
    ({"lease_holder": "dot", "lease_until": None}, False)])
async def test_unfinished_card_needs_somebody(sqlite_db, status, held, expected):
    await card(**{"status": status, "responsible": None, **held})
    await journal()
    assert await admitted(*ci_letter()) is expected


@pytest.mark.parametrize("later,changes,expected", [
    ("succeeded", {}, True), ("superseded_by_green", {}, True), ("not_failure", {}, False),
    ("pending", {}, False), (None, {}, False), ("succeeded", {"recovery_hold": True}, False),
    ("succeeded", {"waiting_decision_owner": "owner"}, False)])
async def test_green_run_needs_no_holder(sqlite_db, later, changes, expected):
    await card(responsible=None, **changes)
    await journal()
    async with get_session() as db:
        (await db.get(OfficeMailItemRow, KEY)).data = {"later": later}
    assert await admitted(*ci_letter()) is expected
