"""A GitHub "run failed" letter from arrival through the check to the mark request."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from ci_mail_kit import KEY, PAYLOAD, RUN, arrive, card, ci_env, ci_letter, journal
from dashboard import watchdog_loop
from dashboard.console.inbox import mark_read as caller
from dashboard.console.inbox import mark_read_permit, rapid, repo
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import Gmail, audit, wire
from office_mail_fake import MAILBOX, PR_URL, FakeGithub, run_body
from test_inbox_recovery import configure, lease
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest.gmail_mark_read import MarkRead
from vera_shared.office.mail_intake import ci_service
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


async def world(monkeypatch, mode, *, google=None, run=None):
    google = google or Gmail(labels=("INBOX", "UNREAD"), payload=PAYLOAD)
    transport = await wire(monkeypatch, google, mode)
    async with get_session() as db:
        db.add(GmailAccountRow(email=MAILBOX, refresh_token_enc=encrypt("synthetic-refresh")))
    calls = []

    def client():
        calls.append(1)
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(caller, "_client", client)
    github = FakeGithub()
    github.runs[RUN] = run or run_body(RUN)

    async def intake(**kwargs):
        return await ci_service.run_once(github.transport(), **kwargs)

    monkeypatch.setattr(watchdog_loop, "mail_intake_once", intake)
    await configure()
    await watchdog_loop.mail_intake_pass()  # the first pass only puts the cursor
    return google, github, calls


async def settle():
    await watchdog_loop.mail_intake_pass()
    for task in list(caller._running):
        await task


@pytest.mark.parametrize("mode,result", [("dry_run", "would_mark"), ("on", "marked"), ("off", None)])
@pytest.mark.parametrize("dispatcher_first", [True, False])
async def test_letter_is_marked_after_the_check(sqlite_db, monkeypatch, mode, result, dispatcher_first):
    google, _, calls = await world(monkeypatch, mode)
    await open_task(room="main", task_id="active-pr", agent="author", title="Fix", paths=None,
                    refs=[{"kind": "url", "ref": PR_URL}])
    await arrive()
    ticket = await lease(1)
    if dispatcher_first:
        await rapid.process_event(ticket)
        assert (await st.find(repo.RECEIPT, "1"))["decision"] == "pending"
        assert not caller._running and not calls
    await settle()
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["ci_key"], receipt["task_ids"]) == (KEY, ["active-pr"])
    assert [row.args["result"] for row in await audit()] == ([result] if result else [])
    assert len(google.writes) == (mode == "on") and len(calls) == (mode != "off")
    assert ("UNREAD" in google.labels) == (mode != "on")


@pytest.mark.parametrize("run,marked", [
    ({"conclusion": "success"}, True),
    ({"conclusion": "cancelled"}, False), ({"status": "in_progress", "conclusion": None}, False)])
async def test_rerun_state_decides(sqlite_db, monkeypatch, run, marked):
    _, _, calls = await world(monkeypatch, "dry_run", run={**run_body(RUN), **run})
    await arrive()
    await settle()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory" and bool(calls) is marked


async def test_run_that_never_started_is_marked_like_a_failure_once_its_card_is_open(sqlite_db, monkeypatch):
    _, _, calls = await world(monkeypatch, "dry_run", run=run_body(RUN, conclusion="startup_failure"))
    await arrive()
    await settle()
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["decision"], receipt["task_ids"]) == ("action", ["ci-muai-pr191-19"]) and calls


async def test_unavailable_run_stays_unread(sqlite_db, monkeypatch):
    _, github, calls = await world(monkeypatch, "dry_run")
    github.broken.add(RUN)
    await arrive()
    for _ in range(ci_service.MAX_ATTEMPTS):
        await settle()
    assert (await st.find(repo.RECEIPT, "1"))["ci_key"].startswith("ci-unverified:") and not calls


async def test_dry_intake_and_legacy_triage_never_ask(sqlite_db, monkeypatch):
    _, _, calls = await world(monkeypatch, "dry_run")
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "dry")
    await arrive()
    await watchdog_loop.mail_intake_pass()
    assert not caller._running
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("INBOX_TRIAGE", "legacy")
    await arrive(2, "def456")
    await settle()
    assert not calls


@pytest.mark.parametrize("field", ["occurred_at", "received_at"])
async def test_old_letter_is_not_marked(sqlite_db, monkeypatch, field):
    _, _, calls = await world(monkeypatch, "dry_run")
    await arrive(**{field: utc_naive_now() - timedelta(hours=2)})
    await settle()
    assert (await st.find(repo.RECEIPT, "1"))["ci_key"] == KEY and not calls


async def test_off_reads_nothing(monkeypatch):
    monkeypatch.setenv("GMAIL_MARK_READ", "off")
    assert caller.after_ci(1) is None and not caller._running


@pytest.mark.parametrize("google,code", [
    ({"payload": {**PAYLOAD, "headers": PAYLOAD["headers"][1:]}}, "sender_unproven"),
    ({"payload": PAYLOAD, "labels": ("UNREAD", "IMPORTANT")}, "kept_for_owner")])
async def test_gmail_side_refusals_stay(sqlite_db, monkeypatch, google, code):
    double, _, _ = await world(monkeypatch, "on", google=Gmail(**google))
    await arrive()
    await settle()
    assert [row.args["result"] for row in await audit()] == [code] and not double.writes


@pytest.mark.parametrize("reaction,code", [
    ("assign", None), ("needs_owner", "decision_changed"), ("security_alert", "decision_changed")])
async def test_permit_applies_the_same_rule(sqlite_db, monkeypatch, reaction, code):
    monkeypatch.setenv("GMAIL_MARK_READ", "dry_run")
    await arrive()
    await card()
    await journal()
    receipt = await st.put(repo.RECEIPT, "1", ci_letter()[1])
    async with get_session() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="1", reaction=reaction))
    asked = MarkRead(event_id=1, message_id="abc123", account=MAILBOX,
                     decision=mark_read_permit.stamp(receipt))
    assert await mark_read_permit.refusal(asked) == code
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", "")
    assert await mark_read_permit.refusal(asked) == (code or "not_admitted")
