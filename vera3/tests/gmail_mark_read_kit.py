"""Synthetic letter, saved decision, Gmail double and the two services wired in memory."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
from dashboard.console.inbox import mark_read_permit, repo
from dashboard.console.studio_team import state as st
from fastapi import FastAPI
from ingestor_gmail import hub_http, mark_read
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_recovery import configure
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.timeutil import utc_naive_now

MAILBOX = "owner@example.test"
WORK = "someone@itstep.org"
SECRET = "synthetic-internal-secret"
MODIFY = "https://www.googleapis.com/auth/gmail.modify"
READONLY = "https://www.googleapis.com/auth/gmail.readonly"
PLAIN = {"mimeType": "text/plain", "filename": "", "body": {"data": "c3ludGhldGlj"}}


class Gmail:
    def __init__(self, *, scope=MODIFY, labels=("INBOX", "UNREAD", "CATEGORY_PROMOTIONS"),
                 fail=0, payload=PLAIN, answer=None):
        self.scope, self.fail, self.payload, self.answer = scope, fail, payload, answer
        self.labels = None if labels is None else list(labels)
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
            found = {"id": "abc123", "payload": self.payload, "labelIds": self.labels}
            return httpx.Response(200, json={k: v for k, v in found.items() if v is not None})
        assert request.url.path.endswith("/messages/abc123/modify")
        if self.fail:
            return httpx.Response(self.fail, json={"error": "synthetic google detail"})
        if self.answer is not None:
            return httpx.Response(200, json=self.answer)
        for label in json.loads(request.content)["removeLabelIds"]:
            self.labels.remove(label)
        return httpx.Response(200, json={"id": "abc123", "labelIds": self.labels})


def letter(**changes):
    """An admitted row and receipt; `part__name=value` changes one field."""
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


async def seed_letter(db, *, at=None, status="done", received=None, meta=None):
    row, _ = letter()
    await configure()
    await add(db, EventRow(
        id=1, source="gmail", account=MAILBOX, source_event_id=event_key(MAILBOX, "abc123"),
        content_text=row["content"], project="news", occurred_at=at or utc_naive_now(),
        received_at=received or utc_naive_now(), metadata_={**row["meta"], **(meta or {})},
        triage_status=status, importance=10, triage_metadata=row["triage"]))


async def seed_decision(**changes):
    return await st.put(repo.RECEIPT, "1", {**letter()[1], **changes})


async def wire(monkeypatch, google, mode):
    """Gmail ingestor over a fake Google, asking the real dashboard permit."""
    monkeypatch.setenv("GMAIL_MARK_READ", mode)
    dashboard = FastAPI()
    dashboard.include_router(mark_read_permit.router)
    monkeypatch.setattr(mark_read, "permit_client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dashboard)))
    monkeypatch.setattr(hub_http, "google_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(google.handler)))
    async with get_session() as db:
        for email in (MAILBOX, WORK):
            db.add(GmailAccountRow(email=email, refresh_token_enc=encrypt("synthetic-refresh")))
    ingestor = FastAPI()
    ingestor.include_router(mark_read.router())
    return httpx.ASGITransport(app=ingestor)


async def post(transport, *, secret=SECRET, **changes):
    receipt = await st.find(repo.RECEIPT, "1")
    body = {"event_id": 1, "account": MAILBOX, "message_id": "abc123",
            "decision": mark_read_permit.stamp(receipt or {}), **changes}
    async with httpx.AsyncClient(transport=transport, base_url="http://test-gmail") as client:
        return await client.post(gmail_mark_read.PATH, headers={"X-Internal-Secret": secret},
                                 json=body)


async def audit():
    async with get_session() as db:
        return list(await db.scalars(select(McpAuditRow).order_by(McpAuditRow.id)))


HOURS_AGO = timedelta(hours=3)
