"""Bounded automatic Gmail pilot. All provider replies and addresses are synthetic."""
from __future__ import annotations

import json

import httpx
import pytest
from ci_mail_kit import KEY, PAYLOAD, RUN, arrive, ci_env, ci_letter, journal
from ci_path_kit import change, pr_card, settle, world
from dashboard.console.inbox import mark_read_permit
from dashboard.console.inbox.mark_read_later import ask_later
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import Gmail, audit
from ingestor_gmail import mark_read as ingestor_mark_read
from office_mail_fake import MAILBOX, REPO, run_body
from vera_shared.db.models import EventRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import mark_read as caller
from vera_shared.inbox.runtime_rapid.mark_read_timing import stamp
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_mark_read import MarkRead

pytestmark = pytest.mark.asyncio
ENV = "GMAIL_MARK_READ_EXACT"
MID = "abc123"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)
    monkeypatch.delenv(ENV, raising=False)


def exact(monkeypatch, account=MAILBOX, mid=MID):
    monkeypatch.setenv(ENV, json.dumps([{"account": account, "message_id": mid}]))


def proven(run, conclusion="failure", **changes):
    body = run_body(run, conclusion=conclusion)
    return {**body, "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
            "run_number": run, **changes}


async def test_exact_scope_distinguishes_absent_from_empty_and_invalid(monkeypatch):
    assert gmail_mark_read.exact_scope() is None
    for raw in ("", "[]", "null", "{}", "oops", '[{"account":"me@example.com","message_id":"*"}]',
                '[{"account":"a@example.com","account":"b@example.com","message_id":"abc123"}]',
                json.dumps([{"account": MAILBOX, "message_id": MID}] * 11)):
        monkeypatch.setenv(ENV, raw)
        assert gmail_mark_read.exact_scope() == frozenset()
    exact(monkeypatch, MAILBOX.upper())
    assert gmail_mark_read.exact_scope() == {(MAILBOX.lower(), MID)}
    assert not gmail_mark_read.scoped(MarkRead(event_id=1, account="wrong@example.com", message_id=MID,
                                             decision="a" * 64, exact=True), gmail_mark_read.exact_scope())


async def test_same_run_now_success_is_proven_without_an_unrelated_green(sqlite_db, monkeypatch):
    exact(monkeypatch)
    google, _, calls = await world(monkeypatch, "dry_run", run=proven(RUN, "success"))
    await arrive()
    await settle()
    assert calls and "UNREAD" in google.labels and not google.writes
    assert [row.args["result"] for row in await audit()] == ["would_mark"]


async def test_exact_processed_samples_only_dry_run_never_writes(sqlite_db, monkeypatch):
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "dry_run", run=proven(RUN))
    github.newest = proven(RUN + 1, "success")
    await arrive()
    await arrive(2, letter_id="def456")  # same processed run, another message ID
    await settle()
    assert len(calls) == 1
    assert [(row.args["event_id"], row.args["result"]) for row in await audit()] == [(1, "would_mark")]
    assert "UNREAD" in google.labels and not google.writes
    await ask_later()
    for task in list(caller._running):
        await task
    assert len(calls) == 1  # neither the completed pilot nor the unlisted duplicate is asked again


@pytest.mark.parametrize("change", [
    {"workflow_id": 99}, {"head_branch": "another"}, {"repository": {"full_name": "other/repo"}},
    {"head_repository": {"full_name": "other/repo"}}, {"status": "in_progress"},
    {"id": RUN - 1}, {"run_number": RUN - 1}, {"repository": None}, {"run_number": None},
    {"head_repository": {"full_name": "not a repo"}},
])
async def test_mismatched_or_unproven_green_never_reaches_gmail(sqlite_db, monkeypatch, change):
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "dry_run", run=proven(RUN))
    github.newest = proven(RUN + 1, "success", **change)
    await arrive()
    await settle()
    assert not calls and not google.requests and not google.writes and "UNREAD" in google.labels


@pytest.mark.parametrize("change", [{"repository": {"full_name": "other/repo"}}, {"repository": None}])
async def test_unproven_source_cannot_borrow_green_proof(sqlite_db, monkeypatch, change):
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "dry_run", run=proven(RUN, **change))
    github.newest = proven(RUN + 1, "success")
    await arrive()
    await settle()
    assert not calls and not google.requests and "UNREAD" in google.labels


@pytest.mark.parametrize("raw", ["", "[]", "malformed", '[{"account":"else@example.com","message_id":"abc123"}]'])
async def test_explicit_bad_or_other_scope_never_reaches_gmail(sqlite_db, monkeypatch, raw):
    monkeypatch.setenv(ENV, raw)
    google, github, calls = await world(monkeypatch, "dry_run", run=proven(RUN))
    github.newest = proven(RUN + 1, "success")
    await arrive()
    await settle()
    assert not calls and not google.requests and not google.writes


async def test_legacy_harmless_journal_without_provider_proof_is_refused(sqlite_db, monkeypatch):
    exact(monkeypatch)
    monkeypatch.setenv("GMAIL_MARK_READ", "dry_run")
    await arrive()
    await journal(decision="ignored", reason="superseded_by_green", tasks=())
    receipt = await st.put(repo.RECEIPT, "1", {**ci_letter()[1], "decision": "memory",
                                               "task_id": None, "task_ids": []})
    asked = MarkRead(event_id=1, message_id=MID, account=MAILBOX,
                     decision=stamp(receipt), exact=True)
    assert receipt["ci_key"] == KEY
    assert await mark_read_permit.refusal(asked) == "not_admitted"
    assert await mark_read_permit.refusal(asked.model_copy(update={"exact": False})) == "outside_exact_scope"


async def test_exact_scope_does_not_admit_unfinished_developer_card(sqlite_db, monkeypatch):
    exact(monkeypatch)
    google, _, calls = await world(monkeypatch, "dry_run", run=proven(RUN))
    await pr_card()
    await arrive()
    await settle()
    assert not calls and not google.requests and "UNREAD" in google.labels


@pytest.mark.parametrize("labels", [("UNREAD", "IMPORTANT"), ("UNREAD", "STARRED")])
async def test_exact_scope_keeps_important_or_starred(sqlite_db, monkeypatch, labels):
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "dry_run", google=Gmail(labels=labels, payload=PAYLOAD),
                                         run=proven(RUN))
    github.newest = proven(RUN + 1, "success")
    await arrive()
    await settle()
    assert calls and not google.writes and "UNREAD" in google.labels
    assert [row.args["result"] for row in await audit()] == ["kept_for_owner"]


async def test_sensitive_ci_text_is_kept_even_when_processed(sqlite_db, monkeypatch):
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "dry_run", run=proven(RUN))
    github.newest = proven(RUN + 1, "success")
    await arrive()
    await change(EventRow, 1, content_text=ci_letter()[0]["content"] + "\nSecurity alert")
    await settle()
    assert not calls and not google.requests and "UNREAD" in google.labels


async def test_exact_ingestor_rejects_legacy_permit_without_scope_echo(sqlite_db, monkeypatch):
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "dry_run", run=proven(RUN))
    github.newest = proven(RUN + 1, "success")
    monkeypatch.setattr(ingestor_mark_read, "permit_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"refused": None}))))
    await arrive()
    await settle()
    assert calls and not google.requests and not google.writes
    assert [row.args["result"] for row in await audit()] == ["permit_unavailable"]


async def test_exact_matching_write_is_idempotent_in_fake_gmail(sqlite_db, monkeypatch):
    # Explicit on is synthetic here only. No production configuration is changed.
    exact(monkeypatch)
    google, github, calls = await world(monkeypatch, "on", run=proven(RUN))
    github.newest = proven(RUN + 1, "success")
    await arrive()
    await settle()
    task = caller.after_ci(1)
    assert task is not None
    await task
    assert len(google.writes) == 1 and len(calls) == 2
    assert "UNREAD" not in google.labels
    assert [row.args["result"] for row in await audit()] == ["marked", "already_read"]
