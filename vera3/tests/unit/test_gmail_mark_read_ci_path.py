"""A GitHub "run failed" letter from arrival through the check to the mark request."""
from __future__ import annotations

from datetime import timedelta

import pytest
from ci_mail_kit import KEY, PAYLOAD, RUN, arrive, card, ci_env, ci_letter, journal
from ci_path_kit import pr_card, settle, world
from dashboard import watchdog_loop
from dashboard.console.inbox import mark_read_permit
from dashboard.console.inbox.mark_read_later import ask_later
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import Gmail, audit
from office_mail_fake import MAILBOX, SHA, run_body
from test_inbox_recovery import lease
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import mark_read as caller
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.inbox.runtime_rapid.mark_read_timing import stamp
from vera_shared.ingest.gmail_mark_read import MarkRead
from vera_shared.office.mail_intake import ci_service
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


@pytest.mark.parametrize("mode,result", [("dry_run", "would_mark"), ("on", "marked"), ("off", None)])
@pytest.mark.parametrize("dispatcher_first", [True, False])
async def test_letter_is_marked_after_the_check(sqlite_db, monkeypatch, mode, result, dispatcher_first):
    google, _, calls = await world(monkeypatch, mode)
    await pr_card()
    await arrive()
    ticket = await lease(1)
    if dispatcher_first:
        await rapid.process_event(ticket)
        assert (await st.find(repo.RECEIPT, "1"))["decision"] == "pending"
        assert not caller._running and not calls
    await settle()
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["ci_key"], receipt["task_ids"]) == (f"{KEY}:{SHA}", ["active-pr"])
    assert [row.args["result"] for row in await audit()] == ([result] if result else [])
    assert len(google.writes) == (mode == "on") and len(calls) == (mode != "off")
    assert ("UNREAD" in google.labels) == (mode != "on")


@pytest.mark.parametrize("run,marked", [
    ({"conclusion": "success"}, True),
    ({"conclusion": "cancelled"}, True), ({"status": "in_progress", "conclusion": None}, True),
    ({"conclusion": "action_required"}, False)])  # the repository owner has to allow the run
async def test_run_without_a_failure_is_read_unless_it_waits_for_the_owner(sqlite_db, monkeypatch, run, marked):
    _, _, calls = await world(monkeypatch, "dry_run", run={**run_body(RUN), **run})
    await arrive()
    await settle()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory" and bool(calls) is marked


async def test_run_that_never_started_is_marked_like_a_failure_once_its_card_is_open(sqlite_db, monkeypatch):
    _, _, calls = await world(monkeypatch, "dry_run", run=run_body(RUN, conclusion="startup_failure"))
    await pr_card()
    await arrive()
    await settle()
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["decision"], receipt["task_ids"]) == ("action", ["active-pr"]) and calls


async def test_unavailable_run_stays_unread(sqlite_db, monkeypatch):
    _, github, calls = await world(monkeypatch, "dry_run")
    github.broken.add(RUN)
    await arrive()
    for _ in range(ci_service.MAX_ATTEMPTS):
        await settle()
    assert (await st.find(repo.RECEIPT, "1"))["ci_key"].startswith("ci-unverified:") and not calls


async def test_dry_intake_never_asks(sqlite_db, monkeypatch):
    _, _, calls = await world(monkeypatch, "dry_run")
    await pr_card()
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "dry")
    await arrive()
    await watchdog_loop.mail_intake_pass()
    assert not caller._running
    assert not calls


@pytest.mark.parametrize("field", ["occurred_at", "received_at"])
async def test_old_letter_is_not_marked(sqlite_db, monkeypatch, field):
    _, _, calls = await world(monkeypatch, "dry_run")
    await pr_card()
    await arrive(**{field: utc_naive_now() - timedelta(hours=25)})
    await settle()
    assert (await st.find(repo.RECEIPT, "1"))["ci_key"] == f"{KEY}:{SHA}" and not calls


async def test_off_reads_nothing(monkeypatch):  # there is no database here
    monkeypatch.setenv("GMAIL_MARK_READ", "off")
    assert caller.after_ci(1) is None and not caller._running
    await ask_later()


@pytest.mark.parametrize("google,code", [
    ({"payload": {**PAYLOAD, "headers": PAYLOAD["headers"][1:]}}, "sender_unproven"),
    ({"payload": PAYLOAD, "labels": ("UNREAD", "IMPORTANT")}, "kept_for_owner")])
async def test_gmail_side_refusals_stay(sqlite_db, monkeypatch, google, code):
    double, _, _ = await world(monkeypatch, "on", google=Gmail(**google))
    await pr_card()
    await arrive()
    for _ in range(3):  # a final refusal is not repeated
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
                     decision=stamp(receipt))
    assert await mark_read_permit.refusal(asked) == code
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", "")
    assert await mark_read_permit.refusal(asked) == (code or "not_admitted")


@pytest.mark.parametrize("intake", ["off", "dry"])
async def test_without_the_intake_the_dispatcher_decision_is_enough(sqlite_db, monkeypatch, intake):
    google, _, calls = await world(monkeypatch, "dry_run")
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", intake)
    await arrive()
    await rapid.process_event(await lease(1))
    for task in list(caller._running):
        await task
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["decision"], receipt["reaction"], receipt.get("ci_key")) == ("memory", "ci", None)
    assert [row.args["result"] for row in await audit()] == ["would_mark"] and len(calls) == 1
