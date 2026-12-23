"""Mark unimportant mail as read: the narrow Gmail action, the admission rule and the call."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from dashboard.console.inbox import mark_read as caller
from dashboard.console.inbox import rapid, repo
from dashboard.console.inbox.mark_read_gate import may_mark_read
from dashboard.console.studio_team import state as st
from fastapi import FastAPI
from ingestor_gmail import hub_http, mark_read
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_recovery import configure, lease
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MAILBOX = "owner@example.test"
WORK = "someone@itstep.org"
SECRET = "synthetic-internal-secret"
MODIFY = "https://www.googleapis.com/auth/gmail.modify"
READONLY = "https://www.googleapis.com/auth/gmail.readonly"


class Gmail:
    def __init__(self, *, scope=MODIFY, labels=("INBOX", "UNREAD", "CATEGORY_PROMOTIONS"), fail=0):
        self.scope, self.labels, self.fail = scope, list(labels), fail
        self.requests = []

    @property
    def writes(self):
        return [r for r in self.requests
                if r.method != "GET" and r.url.host != "oauth2.googleapis.com"]

    def handler(self, request):
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "synthetic", "scope": self.scope})
        if request.method == "GET":
            assert request.url.path.endswith("/messages/abc123")
            return httpx.Response(200, json={"id": "abc123", "labelIds": self.labels})
        assert request.url.path.endswith("/messages/abc123/modify")
        if self.fail:
            return httpx.Response(self.fail, json={"error": "synthetic google detail"})
        for label in json.loads(request.content)["removeLabelIds"]:
            self.labels.remove(label)
        return httpx.Response(200, json={"id": "abc123", "labelIds": self.labels})


@pytest.fixture
def secrets(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("INTERNAL_SECRET", SECRET)


async def ingestor(monkeypatch, google, mode):
    monkeypatch.setenv("GMAIL_MARK_READ", mode)
    monkeypatch.setattr(hub_http, "google_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(google.handler)))
    async with get_session() as db:
        for email in (MAILBOX, WORK):
            db.add(GmailAccountRow(email=email, refresh_token_enc=encrypt("synthetic-refresh")))
    app = FastAPI()
    app.include_router(mark_read.router())
    return httpx.ASGITransport(app=app)


async def post(transport, account=MAILBOX, secret=SECRET):
    async with httpx.AsyncClient(transport=transport, base_url="http://test-gmail") as client:
        return await client.post(gmail_mark_read.PATH, headers={"X-Internal-Secret": secret},
                                 json={"message_id": "abc123", "account": account})


async def audit():
    async with get_session() as db:
        return list(await db.scalars(select(McpAuditRow).order_by(McpAuditRow.id)))


@pytest.mark.parametrize("value", ["", "off", "yes", "1"])
async def test_unknown_mode_is_off(monkeypatch, value):
    monkeypatch.setenv("GMAIL_MARK_READ", value)
    assert gmail_mark_read.mode() == "off"


async def test_on_removes_only_unread_once_and_audits_without_mail(sqlite_db, monkeypatch, secrets):
    google = Gmail()
    transport = await ingestor(monkeypatch, google, "on")
    assert (await post(transport)).json() == {"result": "marked"}
    assert (await post(transport)).json() == {"result": "already_read"}
    write, = google.writes
    assert write.method == "POST" and json.loads(write.content) == {"removeLabelIds": ["UNREAD"]}
    assert google.labels == ["INBOX", "CATEGORY_PROMOTIONS"]
    first, second = await audit()
    assert set(first.args) == {"message_id", "account_id", "result"}
    assert (first.before, first.after) == ({"unread": True}, {"unread": False})
    assert (second.before, second.after) == ({"unread": False}, {"unread": False})
    assert MAILBOX not in json.dumps([first.args, first.before, first.after, first.client])


@pytest.mark.parametrize("mode,scope,status,result,unread", [
    ("off", MODIFY, 409, "mark_read_off", None),
    ("dry_run", READONLY, 200, "would_mark", True),
    ("on", READONLY, 403, "no_modify_scope", None),
])
async def test_modes_that_never_write(sqlite_db, monkeypatch, secrets, mode, scope, status,
                                      result, unread):
    google = Gmail(scope=scope)
    response = await post(await ingestor(monkeypatch, google, mode))
    assert response.status_code == status
    assert response.json().get("result", response.json().get("detail")) == result
    assert not google.writes
    row, = await audit()
    assert row.args["result"] == result
    assert row.after == (None if unread is None else {"unread": unread})


async def test_work_mailbox_wrong_secret_and_gmail_error(sqlite_db, monkeypatch, secrets):
    google = Gmail(fail=500)
    transport = await ingestor(monkeypatch, google, "on")
    assert (await post(transport, secret="wrong")).status_code == 401
    refused = await post(transport, account=WORK)
    assert refused.status_code == 404 and not google.requests
    failed = await post(transport)
    assert (failed.status_code, failed.json()["detail"]) == (502, "google_http_500")
    work, error = await audit()
    assert work.args["account_id"] is None
    assert (error.before, error.after) == ({"unread": True}, None)


def letter(**changes):
    row = {"source": "gmail", "account": MAILBOX, "project": "personal", "status": "done",
           "nature": "world_event", "importance": 10,
           "content": "Weekly digest of garden ideas https://example.test/a?utm=1",
           "meta": {"bulk": ["list-unsubscribe"], "direction": "received", "subject": "Garden ideas"},
           "triage": {"needs_action": False, "topics": ["новости"],
                      "signals": [{"type": "news", "summary": "garden", "date": None}]}}
    receipt = {"decision": "noise", "reaction": "noise", "importance": 10, "task_id": None}
    for key, value in changes.items():
        part, _, name = key.partition("__")
        if not name:
            row[part] = value
        elif part == "receipt":
            receipt[name] = value
        else:
            row[part] = {**row[part], name: value}
    return row, receipt


async def test_quiet_newsletter_is_admitted():
    assert may_mark_read(*letter())
    assert may_mark_read(*letter(receipt__decision="memory", receipt__reaction="ask",
                                 receipt__dispatcher_reaction="no_action"))


@pytest.mark.parametrize("changes", [
    {"meta__bulk": []},  # personal letter
    {"meta__direction": "sent"},
    {"source": "telegram"},
    {"account": WORK},
    {"content": "Your invoice 123 is ready"},
    {"content": "Special price $19"},
    {"content": "Оплата по тарифу"},
    {"meta__subject": "New sign-in to your account"},
    {"content": "Your verification code"},
    {"meta__subject": "New vacancy for you"},
    {"content": "Договор действует до 12.01"},
    {"content": "Can you reply?"},
    {"triage__topics": ["финансы"]},
    {"triage__needs_action": True},
    {"triage__needs_action": None},
    {"triage__signals": [{"type": "task"}]},
    {"triage__signals": [{"type": "anomaly"}]},
    {"triage__signals": [{"type": "question"}]},
    {"triage__signals": [{"type": "security_alert"}]},
    {"triage__signals": [{"type": "news", "date": "2027-01-01"}]},
    {"triage__signals": None},
    {"triage__topics": None},
    {"triage": None},
    {"meta": None},
    {"content": ""},
    {"status": "pending"},
    {"importance": None},
    {"importance": 50},
    {"receipt__importance": 70},
    {"receipt__importance": None},
    {"receipt__decision": "pending"},
    {"receipt__decision": "action"},
    {"receipt__task_id": "card"},
    {"receipt__question": "?"},
    {"receipt__review": True},
    {"receipt__fallback": "TimeoutError"},
    {"receipt__reaction": "verify_after_triage"},
    {"receipt__reaction": "finance"},
    {"receipt__dispatcher_reaction": "needs_owner"},
    {"receipt__dispatcher_reaction": "reply_needed"},
    {"receipt__security": {"system": "x"}},
])
async def test_doubt_keeps_the_letter_unread(changes):
    assert not may_mark_read(*letter(**changes))


async def test_missing_receipt():
    assert not may_mark_read(letter()[0], None)


async def seed_letter(sqlite_db, at=None, status="done"):
    row, _ = letter()
    await configure()
    await add(sqlite_db, EventRow(
        id=1, source="gmail", account=MAILBOX, source_event_id=event_key(MAILBOX, "abc123"),
        content_text=row["content"], project="news", occurred_at=at or utc_naive_now(),
        metadata_=row["meta"], triage_status=status, importance=10,
        triage_metadata={**row["triage"], "signals": []}))


async def decide_and_wait(monkeypatch):
    agent = AsyncMock(return_value={"route": "noise", "importance": 10})
    await rapid.process_event(await lease(1), agent=agent)
    for task in list(caller._running):
        await task


@pytest.mark.parametrize("mode,writes", [("off", 0), ("dry_run", 0), ("on", 1)])
async def test_call_follows_the_saved_decision(sqlite_db, monkeypatch, secrets, mode, writes):
    google = Gmail()
    transport = await ingestor(monkeypatch, google, mode)
    calls = []

    def client():
        calls.append(1)
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(caller, "_client", client)
    await seed_letter(sqlite_db)
    await decide_and_wait(monkeypatch)
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "noise"
    assert len(calls) == (mode != "off") and len(google.writes) == writes
    assert bool(google.requests) == (mode != "off")


async def test_old_and_repeated_inputs_are_not_marked(monkeypatch):
    monkeypatch.setenv("GMAIL_MARK_READ", "on")
    now = utc_naive_now()
    row = {"id": 1, "source": "gmail", "at": now, "received_at": now}
    assert caller.after_decision({}, {**row, "at": now - timedelta(days=1)}) is None
    for key in ("tail", "manual_retry", "clarification", "revisit"):
        assert caller.after_decision({key: True}, row) is None


async def test_failed_call_keeps_the_decision(sqlite_db, monkeypatch, secrets):
    monkeypatch.setenv("GMAIL_MARK_READ", "on")

    def broken(request):
        raise httpx.ConnectError("synthetic")

    monkeypatch.setattr(caller, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(broken)))
    await seed_letter(sqlite_db)
    await decide_and_wait(monkeypatch)
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "noise"


@pytest.mark.parametrize("final,writes", [("done", 1), ("processing", 0), ("error", 0)])
async def test_letter_decided_before_triage_waits_for_it(sqlite_db, monkeypatch, secrets, final, writes):
    google = Gmail()
    transport = await ingestor(monkeypatch, google, "on")
    monkeypatch.setattr(caller, "_client", lambda: httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(caller, "TRIAGE_WAITS", (0, 0, 0))
    await seed_letter(sqlite_db, status="pending")
    reads = []
    events = repo.events

    async def triage_ends_between_reads(**kwargs):
        rows = await events(**kwargs)
        if kwargs.get("detail"):
            reads.append(rows[0]["status"])
            async with get_session() as db:
                (await db.get(EventRow, 1)).triage_status = final
        return rows

    monkeypatch.setattr(repo, "events", triage_ends_between_reads)
    await decide_and_wait(monkeypatch)
    assert reads[:2] == ["pending", final] and len(google.writes) == writes


async def test_every_service_of_the_path_gets_the_switch():
    compose = yaml.safe_load((Path(__file__).parents[2] / "infra/docker-compose.yml").read_text())
    for service in ("ingestor-gmail", "dashboard", "dispatcher"):
        assert compose["services"][service]["environment"]["GMAIL_MARK_READ"] == "${GMAIL_MARK_READ:-off}"
