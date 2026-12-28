"""The narrow Gmail action: permission from the database, then UNREAD only."""
from __future__ import annotations

import base64
import json

import httpx
import pytest
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import (
    HOURS_AGO,
    MAILBOX,
    MODIFY,
    PLAIN,
    READONLY,
    SECRET,
    WORK,
    Gmail,
    audit,
    post,
    seed_decision,
    seed_letter,
    wire,
)
from ingestor_gmail import hub_http, mark_read
from ingestor_gmail.message_parse import _format_event, bulk_markers
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import event_repo as repo
from vera_shared.ingest import gmail_mark_read
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("INTERNAL_SECRET", SECRET)
    # SQLite has no trigger of migration 091, so the decision stays in KV here.
    monkeypatch.setenv("INBOX_STORE", "kv")


async def ready(sqlite_db, monkeypatch, google, mode="on", **letter):
    transport = await wire(monkeypatch, google, mode)
    await seed_letter(sqlite_db, **letter)
    await seed_decision()
    return transport


@pytest.mark.parametrize("value", ["", "off", "maybe", "2"])
async def test_unknown_mode_is_off(monkeypatch, value):
    monkeypatch.setenv("GMAIL_MARK_READ", value)
    assert gmail_mark_read.mode() == "off"


async def test_bulk_reasons_cover_what_the_ingestor_writes():
    headers = {"list-unsubscribe": "x", "list-id": "x", "precedence": "bulk"}
    labels = ["CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS", "INBOX"]
    assert set(bulk_markers(headers, labels)) == gmail_mark_read.BULK_REASONS


async def test_on_removes_only_unread_once_and_audits_without_mail(sqlite_db, monkeypatch):
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google)
    assert (await post(transport)).json() == {"result": "marked"}
    assert (await post(transport)).json() == {"result": "already_read"}
    write, = google.writes
    assert write.method == "POST" and json.loads(write.content) == {"removeLabelIds": ["UNREAD"]}
    assert google.labels == ["INBOX", "CATEGORY_PROMOTIONS"]
    first, second = await audit()
    assert set(first.args) == {"message_id", "account_id", "event_id", "result"}
    assert (first.before, first.after) == ({"unread": True}, {"unread": False})
    assert (second.before, second.after) == ({"unread": False}, {"unread": False})
    assert MAILBOX not in json.dumps([first.args, first.before, first.after, first.client])


@pytest.mark.parametrize("subject", [
    "Interbank transfer receipt",
    "Your OpenCode receipt #123",
    "[Bybit]Your Auto Cashback Have Been Successfully Redeemed!",
])
async def test_confirmed_receipt_marks_only_unread_through_permit(sqlite_db, monkeypatch, subject):
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google, meta={"subject": subject})
    assert (await post(transport)).json() == {"result": "marked"}
    write, = google.writes
    assert json.loads(write.content) == {"removeLabelIds": ["UNREAD"]}


async def test_receipt_with_password_request_stays_unread_through_permit(sqlite_db, monkeypatch):
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google,
                            meta={"subject": "Your OpenCode receipt #123: reset password"})
    response = await post(transport)
    assert response.status_code == 409 and not google.writes


@pytest.mark.parametrize("case", ["verified", "unauthenticated", "important", "starred", "urgent", "attachment"])
async def test_high_bank_receipt_uses_real_parser_and_permit(sqlite_db, monkeypatch, case):
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    body = ("Reference Number: TEST12345\nDebit account: 0000000000\n"
            "Transaction amount: 100 VND\nCredit amount: 100 VND")
    auth = "mx.google.com; dmarc=pass header.from=bidv.com.vn"
    if case != "unauthenticated":
        auth += "; dkim=pass header.i=@bidv.com.vn"
    payload = {"mimeType": "text/plain", "filename": "",
               "headers": [{"name": name, "value": val} for name, val in (
                   ("From", "Bank <notice@bidv.com.vn>"), ("To", MAILBOX),
                   ("Subject", "Interbank transfer receipt"), ("Authentication-Results", auth))],
               "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()}}
    letter = _format_event(MAILBOX, {"id": "abc123", "payload": payload})
    assert (letter["metadata_"].get("sender_verified") == "bidv.com.vn") is (case != "unauthenticated")
    labels = ["INBOX", "UNREAD"] + ([case.upper()] if case in ("important", "starred") else [])
    if case == "attachment":
        payload = {"mimeType": "multipart/mixed", "parts": [payload, {"filename": "receipt.pdf"}]}
    google = Gmail(payload=payload, labels=labels)
    transport = await ready(sqlite_db, monkeypatch, google, meta=letter["metadata_"])
    async with get_session() as db:
        row = await db.get(EventRow, 1)
        row.importance, row.nature, row.content_text = 90, "world_event", letter["content_text"]
        row.triage_metadata = {"needs_action": False, "topics": ["финансы"],
                               "signals": [{"type": "event", "date": None}]}
    await seed_decision(decision="memory", reaction="memory", dispatcher_reaction="no_action",
                        importance=90, urgent=case == "urgent")
    response = await post(transport)
    if case == "verified":
        assert response.json() == {"result": "marked"}
        write, = google.writes
        assert json.loads(write.content) == {"removeLabelIds": ["UNREAD"]}
    else:
        assert response.status_code == 409 and not google.writes
    async with get_session() as db:
        assert (await db.get(EventRow, 1)).importance == 90


@pytest.mark.parametrize("mode,scope,status,result,unread", [
    ("off", MODIFY, 409, "mark_read_off", None),
    ("dry_run", READONLY, 200, "would_mark", True),
    ("on", READONLY, 403, "no_modify_scope", None),
])
async def test_modes_that_never_write(sqlite_db, monkeypatch, mode, scope, status, result, unread):
    google = Gmail(scope=scope)
    response = await post(await ready(sqlite_db, monkeypatch, google, mode))
    assert response.status_code == status
    assert response.json().get("result", response.json().get("detail")) == result
    assert not google.writes
    row, = await audit()
    assert row.args["result"] == result
    assert row.after == (None if unread is None else {"unread": unread})


@pytest.mark.parametrize("mode", ["dry_run", "on"])
@pytest.mark.parametrize("asked,code", [
    ({"event_id": 2}, "event_not_found"),
    ({"account": "other@example.test"}, "account_not_found_or_ambiguous"),
    ({"account": WORK}, "account_not_found_or_ambiguous"),
    ({"message_id": "def456"}, "event_mismatch"),
    ({"decision": "0" * 64}, "decision_changed"),
])
async def test_foreign_request_is_refused_before_gmail(sqlite_db, monkeypatch, mode, asked, code):
    google = Gmail()
    response = await post(await ready(sqlite_db, monkeypatch, google, mode), **asked)
    assert response.json()["detail"] == code and response.status_code in (404, 409)
    assert not google.requests


async def test_another_personal_mailbox_is_not_this_event(sqlite_db, monkeypatch):
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google)
    async with get_session() as db:
        from vera_shared.crypto import encrypt
        from vera_shared.db.models_sources import GmailAccountRow
        db.add(GmailAccountRow(email="second@example.test", refresh_token_enc=encrypt("x")))
    assert (await post(transport, account="second@example.test")).json()["detail"] == "event_mismatch"
    assert not google.requests


async def changed_decision(sqlite_db):
    seen = await st.find(repo.RECEIPT, "1")
    await seed_decision(reason="revised")
    from vera_shared.inbox.runtime_rapid.mark_read_timing import stamp
    return {"decision": stamp(seen)}, "decision_changed"


async def missing_decision(sqlite_db):
    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    async with get_session() as db:
        await db.delete(await db.get(Item, (repo.RECEIPT, "1")))
    return {}, "decision_missing"


async def open_decision(sqlite_db):
    await seed_decision(review=True)
    return {}, "not_admitted"


async def owner_reaction(sqlite_db):
    async with get_session() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="1", reaction="reply_needed"))
    return {}, "decision_changed"


@pytest.mark.parametrize("change", [changed_decision, missing_decision, open_decision,
                                    owner_reaction])
async def test_decision_that_no_longer_allows(sqlite_db, monkeypatch, change):
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google)
    asked, code = await change(sqlite_db)
    response = await post(transport, **asked)
    assert (response.status_code, response.json()["detail"]) == (409, code)
    assert not google.requests


@pytest.mark.parametrize("field", ["at", "received"])
async def test_history_is_refused(sqlite_db, monkeypatch, field):
    google = Gmail()
    old = {field: utc_naive_now() - HOURS_AGO}
    response = await post(await ready(sqlite_db, monkeypatch, google, **old))
    assert response.json()["detail"] == "event_not_fresh" and not google.requests


@pytest.mark.parametrize("answer", [
    lambda request: httpx.Response(500),
    lambda request: httpx.Response(200, json={}),
    lambda request: httpx.Response(200, text="not json"),
])
async def test_no_clear_permit_means_no(sqlite_db, monkeypatch, answer):
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google)
    monkeypatch.setattr(mark_read, "permit_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(answer)))
    response = await post(transport)
    assert (response.status_code, response.json()["detail"]) == (502, "permit_unavailable")
    assert not google.requests


PICTURE = {"mimeType": "image/png", "filename": "logo.png",
           "headers": [{"name": "Content-ID", "value": "<logo>"},
                       {"name": "Content-Disposition", "value": "inline; filename=logo.png"}]}


@pytest.mark.parametrize("payload", [
    {"mimeType": "multipart/related", "parts": [
        PLAIN, {**PICTURE, "headers": [{"name": "Content-ID", "value": "<logo>"}]}]},
    {"mimeType": "multipart/mixed", "parts": [PLAIN, PICTURE]},
    {"mimeType": "multipart/related", "parts": [
        PLAIN, {"mimeType": "image/png", "body": {"attachmentId": "synthetic"},
                "headers": [{"name": "Content-ID", "value": "<logo>"}]}]},
])
async def test_ambiguous_image_still_keeps_the_letter(sqlite_db, monkeypatch, payload):
    google = Gmail(payload=payload)
    response = await post(await ready(sqlite_db, monkeypatch, google, "on"))
    assert (response.status_code, response.json()["detail"]) == (409, "has_attachments")
    assert not google.writes


async def test_picture_of_the_body_does_not_keep_the_letter(sqlite_db, monkeypatch):
    google = Gmail(payload={"mimeType": "multipart/related", "parts": [PLAIN, PICTURE]})
    response = await post(await ready(sqlite_db, monkeypatch, google, "on"))
    assert response.status_code == 200 and len(google.writes) == 1


@pytest.mark.parametrize("parts", [
    [PLAIN, {**PICTURE, "headers": [{"name": "Content-ID", "value": "<logo>"},
                                    {"name": "Content-Disposition", "value": "attachment"}]}],
    [PLAIN, {**PICTURE, "headers": []}],
    [PLAIN, {**PICTURE, "mimeType": "application/pdf"}],
    [PLAIN, PICTURE, {"mimeType": "application/pdf", "filename": "receipt.pdf"}],
])
async def test_file_next_to_a_picture_still_keeps_the_letter(sqlite_db, monkeypatch, parts):
    google = Gmail(payload={"mimeType": "multipart/mixed", "parts": parts})
    response = await post(await ready(sqlite_db, monkeypatch, google, "on"))
    assert (response.status_code, response.json()["detail"]) == (409, "has_attachments")
    assert not google.writes


@pytest.mark.parametrize("mode", ["dry_run", "on"])
@pytest.mark.parametrize("double,code", [
    ({"labels": None}, "labels_unknown"),
    ({"labels": ["UNREAD", 7]}, "labels_unknown"),
    ({"ident": "def456"}, "labels_unknown"),
    ({"ident": None}, "labels_unknown"),
    ({"labels": ["UNREAD", "IMPORTANT"]}, "kept_for_owner"),
    ({"labels": ["UNREAD", "STARRED"]}, "kept_for_owner"),
    ({"payload": None}, "attachments_unknown"),
    ({"payload": {"parts": [{"filename": "a.pdf"}]}}, "has_attachments"),
    ({"payload": {"parts": [{"headers": [{"name": "Content-Disposition",
                                          "value": "attachment"}]}]}}, "has_attachments"),
])
async def test_letter_that_stays_unread(sqlite_db, monkeypatch, mode, double, code):
    google = Gmail(**double)
    response = await post(await ready(sqlite_db, monkeypatch, google, mode))
    assert (response.status_code, response.json()["detail"]) == (409, code)
    assert not google.writes


@pytest.mark.parametrize("late,status,code", [
    ("decision", 409, "decision_changed"), ("silence", 502, "permit_unavailable"),
])
async def test_permit_is_asked_again_right_before_the_write(sqlite_db, monkeypatch, late, status, code):
    """The first permit was given; the change came while Gmail was returning the letter."""
    google = Gmail()
    transport = await ready(sqlite_db, monkeypatch, google)
    read = hub_http._get

    async def slow_read(*args, **kwargs):
        message = await read(*args, **kwargs)
        if late == "decision":
            await seed_decision(decision="task")
        else:
            monkeypatch.setattr(mark_read, "permit_client", lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(500))))
        return message

    monkeypatch.setattr(hub_http, "_get", slow_read)
    response = await post(transport)
    assert (response.status_code, response.json()["detail"]) == (status, code)
    assert google.requests and not google.writes
    row, = await audit()
    assert row.args["result"] == code and row.after == {"unread": True}


@pytest.mark.parametrize("answer,after", [
    ({"id": "abc123"}, None),
    ({"id": "abc123", "labelIds": "INBOX"}, None),
    ({"id": "abc123", "labelIds": ["INBOX", None]}, None),
    ({"id": "def456", "labelIds": ["INBOX"]}, None),
    ({"labelIds": ["INBOX"]}, None),
    (["INBOX"], None),
    ({"id": "abc123", "labelIds": ["INBOX", "UNREAD"]}, {"unread": True}),
])
async def test_unconfirmed_write_is_not_success(sqlite_db, monkeypatch, answer, after):
    response = await post(await ready(sqlite_db, monkeypatch, Gmail(answer=answer)))
    assert response.json() == {"result": "not_confirmed"}
    row, = await audit()
    assert row.args["result"] == "not_confirmed" and row.after == after


async def test_wrong_secret_and_gmail_error(sqlite_db, monkeypatch):
    google = Gmail(fail=500)
    transport = await ready(sqlite_db, monkeypatch, google)
    assert (await post(transport, secret="wrong")).status_code == 401 and not google.requests
    failed = await post(transport)
    assert (failed.status_code, failed.json()["detail"]) == (502, "google_http_500")
    row, = await audit()
    assert (row.before, row.after) == ({"unread": True}, None)
