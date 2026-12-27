"""Exact mode of marking read: three refusals, each is 409 and Gmail is never asked. All data is synthetic."""
from __future__ import annotations

import json

import gmail_letter
import httpx
import pytest
from ci_mail_kit import KEY, PAYLOAD, RUN, arrive, ci_env, ci_letter
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import WORK, Gmail, post, seed_decision, seed_letter, wire
from ingestor_gmail import mark_read
from office_mail_fake import MAILBOX, REPO
from test_inbox_recovery import configure
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.inbox import event_repo as repo
from vera_shared.ingest import gmail_mark_read
from vera_shared.office.mail_intake import ci_mark_proof
from vera_shared.office.mail_intake.ci_rules import SUPERSEDED

pytestmark = pytest.mark.asyncio
ENV = "GMAIL_MARK_READ_EXACT"
SOURCE = {"repo": REPO, "head_repo": REPO, "workflow": 7, "branch": "feature", "run": RUN, "number": 4,
          "attempt": 1, "sha": "a" * 40, "event": "pull_request", "status": "completed",
          "conclusion": "failure"}
GREEN = {**SOURCE, "run": RUN + 1, "number": 5, "conclusion": "success"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)
    monkeypatch.delenv(ENV, raising=False)


def listed(monkeypatch, account, message_id="abc123"):
    monkeypatch.setenv(ENV, json.dumps([{"account": account, "message_id": message_id}]))


def dashboard_allows(monkeypatch):
    """A dashboard that says yes to everything: only the ingestor's own check can stop the request."""
    monkeypatch.setattr(mark_read, "permit_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"refused": None, "scope": "exact"}))))


async def refused(transport, code, **changes):
    response = await post(transport, exact=True, **changes)
    assert response.status_code == 409 and response.json()["detail"] == code


async def test_ordinary_mailing_is_refused_in_exact_mode(sqlite_db, monkeypatch):
    """Break: in mark_read_ci.admitted turn `return not exact and may_mark_read(row, receipt)`
    into `return may_mark_read(row, receipt)`."""
    google = Gmail()
    transport = await wire(monkeypatch, google, "dry_run")
    await seed_letter(sqlite_db)
    await seed_decision()
    assert (await post(transport)).json() == {"result": "would_mark"}  # the same letter, ordinary mode
    asked = len(google.requests)
    listed(monkeypatch, gmail_letter.MAILBOX)
    await refused(transport, gmail_mark_read.NOT_ADMITTED)
    assert len(google.requests) == asked and not google.writes


@pytest.mark.parametrize("account,message_id", [(gmail_letter.MAILBOX, "zzz999"), (WORK, "abc123")])
async def test_ingestor_refuses_a_letter_outside_the_list_whatever_the_dashboard_says(
        sqlite_db, monkeypatch, account, message_id):
    """Break: delete the first `gmail_mark_read.scoped(...)` check in ingestor_gmail.mark_read._perform."""
    google = Gmail()
    transport = await wire(monkeypatch, google, "dry_run")
    dashboard_allows(monkeypatch)
    await seed_letter(sqlite_db)
    await seed_decision()
    listed(monkeypatch, account, message_id)
    await refused(transport, "outside_exact_scope")
    assert not google.requests


async def checked_run(monkeypatch, proof):
    """A failed run of the office repository, settled without a card, with the stored proof."""
    google = Gmail(labels=("INBOX", "UNREAD"), payload=PAYLOAD)
    transport = await wire(monkeypatch, google, "dry_run")
    await configure()
    await arrive()
    async with get_session() as db:
        db.add(GmailAccountRow(email=MAILBOX, refresh_token_enc=encrypt("synthetic-refresh")))
        db.add(OfficeMailItemRow(key=KEY, kind="ci", decision="ignored", reason=SUPERSEDED, task_ids=[],
                                 data={ci_mark_proof.PROOF: proof}))
    await st.put(repo.RECEIPT, "1", {**ci_letter()[1], "decision": "memory", "task_id": None, "task_ids": []})
    listed(monkeypatch, MAILBOX)
    return google, transport


def run_proof(**changes):
    return {"version": 1, "source": {**SOURCE, **changes.get("source", {})},
            "green": {**GREEN, **changes.get("green", {})}}


async def test_matching_proof_is_the_only_one_taken(sqlite_db, monkeypatch):
    google, transport = await checked_run(monkeypatch, run_proof())
    response = await post(transport, account=MAILBOX, exact=True)
    assert response.status_code == 200 and response.json() == {"result": "would_mark"}
    assert google.requests and not google.writes


@pytest.mark.parametrize("changes", [
    {"source": {"attempt": 2}},                          # another attempt of the same run
    {"source": {"run": RUN + 5}, "green": {"run": RUN + 6}},   # another run
    {"green": {"run": RUN - 1}},                         # the green one is not newer than the failure
], ids=["other_attempt", "other_run", "green_not_newer"])
async def test_proof_of_another_attempt_or_run_is_not_taken(sqlite_db, monkeypatch, changes):
    """Break: delete the `key != f"ci:{source['repo']}:..."` check in ci_mark_proof.valid
    (the third case: the `green["run"] > source["run"]` part of the last return)."""
    google, transport = await checked_run(monkeypatch, run_proof(**changes))
    await refused(transport, gmail_mark_read.NOT_ADMITTED, account=MAILBOX)
    assert not google.requests
