"""The separate rule for GitHub "run failed" letters, each condition in both directions."""
from __future__ import annotations

from datetime import timedelta

import pytest
from ci_mail_kit import CARD, KEY, RUN, card, ci_env, ci_letter, journal
from office_mail_fake import REPO
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskQuestionRow
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted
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
    ("succeeded", True), ("superseded_by_green", True),
    ("pending", True), ("already_resolved", True), ("branch_without_card", True),
    ("not_failure", False),  # without the stored conclusion nobody knows what the run gave
    ("run_unavailable", False), ("jira_only", False), ("legacy_attempt_unproven", False), (None, False)])
async def test_only_a_checked_run_without_work_for_the_owner_needs_no_card(sqlite_db, reason, expected):
    await journal("ignored", reason, ())
    assert await admitted(*ci_letter(**QUIET)) is expected


@pytest.mark.parametrize("conclusion,expected", [
    ("cancelled", True), ("stale", True), ("neutral", True), ("skipped", True),
    ("action_required", False), ("failure", False), (None, False)])
async def test_run_without_a_failure_is_information_unless_it_waits_for_the_owner(
        sqlite_db, conclusion, expected):
    await journal("ignored", "not_failure", (), data={"ci_facts": {"conclusion": conclusion}})
    assert await admitted(*ci_letter(**QUIET)) is expected


@pytest.mark.parametrize("reason", ["pending", "already_resolved", "branch_without_card", "not_failure"])
async def test_information_is_not_the_proof_of_the_exact_pilot(sqlite_db, reason):
    await journal("ignored", reason, (), data={"ci_facts": {"conclusion": "cancelled"}})
    assert await admitted(*ci_letter(**QUIET))
    assert not await admitted(*ci_letter(**QUIET), exact=True)


async def test_resolved_failure_keeps_the_cards_it_named(sqlite_db):
    await journal("ignored", "already_resolved")
    assert await admitted(*ci_letter(receipt__decision="memory"))
    assert not await admitted(*ci_letter(receipt__decision="memory", receipt__task_ids=["another"]))
    assert not await admitted(*ci_letter())  # an assignment is not what the journal says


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
    {"pending_handoff_to": " Owner "}])
async def test_card_that_waits_for_the_owner(sqlite_db, changes):
    await card(**changes)
    await journal()
    assert not await admitted(*ci_letter())


async def test_handoff_to_another_worker_does_not_imply_an_owner_wait(sqlite_db):
    await card(pending_handoff_to="other")
    await journal()
    assert await admitted(*ci_letter())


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


@pytest.mark.parametrize("status", ["open", "in_progress", "blocked"])
@pytest.mark.parametrize("held", [
    {}, {"responsible": "PM_Astra_Acer"}, {"responsible": "author"},
    {"lease_holder": "dot", "lease_until": utc_naive_now() + timedelta(hours=1)},
    {"lease_holder": "dot", "lease_until": utc_naive_now() - timedelta(minutes=1)},
    {"lease_holder": "dot", "lease_until": None}])
async def test_failure_in_the_office_needs_no_holder(sqlite_db, status, held):
    """The owner's rule of 01.01.2027: read means read, the letter does not wait for the card."""
    await card(**{"status": status, "lease_holder": None, **held})
    await journal()
    assert await admitted(*ci_letter())
    assert not await admitted(*ci_letter(), exact=True)
