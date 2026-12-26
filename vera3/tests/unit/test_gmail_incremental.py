"""Read-only Gmail API on a synthetic transport and a real SQLite event table."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select, update
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest.gmail_ids import event_key, message_id

os.environ.setdefault("GMAIL_CLIENT_ID", "test")
os.environ.setdefault("GMAIL_CLIENT_SECRET", "test")

from ingestor_gmail import (
    gmail_api,
    gmail_cursor,
    gmail_store,
    mailbox,
    mailbox_poll,
    mailbox_sync,
    message_parse,
    poller,
)

pytestmark = pytest.mark.asyncio
START = datetime(2026, 5, 1)
STAMP = "1780000000123"


def added(*ids):
    return {"messagesAdded": [{"message": {"id": key}} for key in ids]}


def msg(mid, labels=()):
    return {"id": mid, "internalDate": STAMP, "labelIds": labels,
            "payload": {"headers": [{"name": "Date", "value": "Fri, 1 May 2026 12:00:00 +0200"}],
                        "parts": [{"filename": "sample.pdf", "body": {"attachmentId": "fixture"}}]}}


class Transport:
    def __init__(self):
        self.queue = []
        self.calls = []
        self.refreshes = 0

    def __call__(self, req):
        if req.url.host == "oauth2.googleapis.com":
            assert req.method == "POST" and req.url.path == "/token"
            self.refreshes += 1
            return httpx.Response(200, json={"access_token": "fixture", "expires_in": 3600})
        assert req.method == "GET" and req.url.host == "gmail.googleapis.com"
        self.calls.append((req.url.path.split("/me/")[1], dict(req.url.params)))
        result = self.queue.pop(0)
        if isinstance(result, int):
            return httpx.Response(result, headers={"Retry-After": "130"}, json={})
        return httpx.Response(200, json=result)


@pytest.fixture
def api(monkeypatch):
    stub = Transport()
    cls = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: cls(transport=httpx.MockTransport(stub), **kw))
    monkeypatch.setattr(mailbox, "decrypt", lambda _: "fake")
    monkeypatch.setattr(gmail_api, "FULL_INTERVAL", 0)
    return stub


async def account(db, name="a", cursor="100"):
    async with db() as s:
        row = GmailAccountRow(email=f"{name}@example.invalid", refresh_token_enc=name,
                              last_polled_at=START if cursor else None, history_id=cursor)
        s.add(row)
    return row


async def reload(db, row):
    async with db() as s:
        return await s.get(GmailAccountRow, row.id)


def ready():
    return mailbox.Mailbox(credential="a", reconcile_at=float("inf"))


async def test_snapshot_precedes_listing_then_replays_inflight_delivery(api, sqlite_db):
    a = await account(sqlite_db, cursor=None)
    box = mailbox.Mailbox()
    api.queue = [{"historyId": "105"}, {"messages": [{"id": "a1"}], "nextPageToken": "b"},
                 msg("a1"), {"messages": [{"id": "a1"}]}]
    assert await mailbox_poll.poll_account(a, box) == 1
    a = await reload(sqlite_db, a)
    assert a.history_id == "105"
    assert [p for p, _ in api.calls] == ["profile", "messages", "messages/a1", "messages"]
    assert api.calls[1][1]["q"] == "newer_than:7d"
    assert api.calls[3][1]["pageToken"] == "b"
    api.queue = [{"history": [added("a1", "a2", "a2")], "nextPageToken": "page", "historyId": "106"},
                 msg("a2"), {"history": [added("a2")], "historyId": "109"}]
    assert await mailbox_poll.poll_account(a, box) == 1
    assert api.calls[-1][1]["startHistoryId"] == "105"
    assert api.calls[-1][1]["pageToken"] == "page"
    assert (await reload(sqlite_db, a)).history_id == "109"
    assert api.refreshes == 1 and not api.queue
    async with sqlite_db() as s:
        rows = list(await s.scalars(select(EventRow)))
        assert len(rows) == 2
        assert all(r.occurred_at == datetime(2026, 5, 1, 10) for r in rows)
        assert all(r.metadata_["gmail_internal_date_ms"] == int(STAMP) for r in rows)
        assert all(r.received_at and r.received_at != r.occurred_at for r in rows)
        assert all("attachmentId" not in str(r.metadata_) for r in rows)


async def test_expired_cursor_and_recovery_limit(api, sqlite_db, monkeypatch):
    a = await account(sqlite_db)
    monkeypatch.setattr(mailbox_sync, "MAX_PER_RUN", 1)
    page = {"messages": [{"id": "a"}, {"id": "b"}]}
    api.queue = [404, {"historyId": "220"}, page, msg("a")]
    assert await mailbox_poll.poll_account(a) == 1
    stale = await reload(sqlite_db, a)
    assert stale.history_id == "100" and stale.last_polled_at == START
    assert api.calls[2][1]["q"] == gmail_cursor.build_query(START)
    api.queue = [404, {"historyId": "223"}, page, msg("b")]
    assert await mailbox_poll.poll_account(stale) == 1
    assert (await reload(sqlite_db, a)).history_id == "223"


async def test_page_failure_replays_only_unwritten_ids(api, sqlite_db):
    a = await account(sqlite_db)
    first = {"history": [added("a")], "nextPageToken": "next"}
    api.queue = [first, msg("a"), 503]
    assert await mailbox_poll.poll_account(a, ready()) == 1
    stale = await reload(sqlite_db, a)
    assert stale.history_id == "100" and stale.last_polled_at == START and stale.last_error
    api.queue = [first, {"history": [added("b")], "historyId": "103"}, msg("b")]
    assert await mailbox_poll.poll_account(stale, ready()) == 1
    assert [path for path, _ in api.calls].count("messages/a") == 1
    row = await reload(sqlite_db, a)
    assert row.history_id == "103" and not row.last_error


async def test_throttle_partial_get_and_database_error_hold_watermark(api, sqlite_db, monkeypatch):
    a = await account(sqlite_db)
    box = ready()
    page = {"history": [added("a")], "historyId": "105"}
    api.queue = [page, 429]
    assert await mailbox_poll.poll_account(a, box) == 0
    assert box.retry_at >= mailbox_poll.monotonic() + 125
    assert await mailbox_poll.poll_account(a, box) == 0 and len(api.calls) == 2
    api.queue = [page, {"id": "wrong"}, page, msg("a")]
    assert await mailbox_poll.poll_account(a, ready()) == 0

    async def broken(_):
        raise RuntimeError("never expose private details")

    monkeypatch.setattr(mailbox_sync, "insert_events", broken)
    assert await mailbox_poll.poll_account(a, ready()) == 0
    current = await reload(sqlite_db, a)
    assert current.history_id == "100" and current.last_error == "RuntimeError"


async def test_deleted_spam_trash_drafts_and_unread_are_not_arrivals(api, sqlite_db):
    a = await account(sqlite_db)
    restore = {"labelsRemoved": [{"message": {"id": "e"}, "labelIds": ["TRASH"]},
                                 {"message": {"id": "f"}, "labelIds": ["UNREAD"]}]}
    api.queue = [{"historyId": "118", "history": [added("a", "b", "c", "d"), restore]},
                 404, msg("b", ["TRASH"]), msg("c", ["DRAFT"]), msg("d", ["SPAM"]), msg("e")]
    assert await mailbox_poll.poll_account(a, ready()) == 1
    assert (await reload(sqlite_db, a)).history_id == "118"
    assert not api.queue and len(api.calls) == 6


async def test_old_keys_do_not_hide_another_mailbox_or_break_attachments(api, sqlite_db):
    a = await account(sqlite_db)
    b = await account(sqlite_db, "b")
    async with sqlite_db() as s:
        s.add(EventRow(source="gmail", source_event_id="aa", account=a.email, occurred_at=START))
    page = {"historyId": "104", "history": [added("aa")]}
    api.queue = [page, page, msg("aa"), {}]
    assert await mailbox_poll.poll_account(a, ready()) == 0
    assert await mailbox_poll.poll_account(b) == 1
    b = await reload(sqlite_db, b)
    api.queue = [{"historyId": "106", "history": [added("aa")]}, {}]
    assert await mailbox_poll.poll_account(b) == 0
    assert [p for p, _ in api.calls].count("messages/aa") == 1
    assert message_id(b.email, event_key(b.email, "aa")) == "aa"
    assert message_id(a.email, event_key(b.email, "aa")) == ""
    assert message_id(a.email, "aa") == "aa"
    assert (await reload(sqlite_db, b)).history_id == "106"


async def test_matching_ids_in_two_new_mailboxes(api, sqlite_db):
    for label in ("a", "b"):
        row = await account(sqlite_db, label)
        api.queue = [{"historyId": "110", "history": [added("aa")]}, msg("aa"), {}]
        assert await mailbox_poll.poll_account(row) == 1
    async with sqlite_db() as s:
        ids = set(await s.scalars(select(EventRow.source_event_id)))
        assert len(ids) == 2


async def test_pause_and_rotated_credentials_block_stale_writes(api, sqlite_db):
    row = await account(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(GmailAccountRow).values(is_active=False))
    assert await gmail_store.load_pollable_accounts() == []
    api.queue = [{"historyId": "110", "history": [added("aa")]}]
    assert await mailbox_poll.poll_account(row, ready()) == 0
    assert (await reload(sqlite_db, row)).history_id == "100"
    async with sqlite_db() as s:
        await s.execute(update(GmailAccountRow).values(is_active=True, refresh_token_enc="new"))
    await gmail_store.mark_account_failed(row, "revoked", needs_reauth=True)
    assert len(await gmail_store.load_pollable_accounts()) == 1
    await gmail_store.mark_account_polled(row, START, cursor="110")
    assert (await reload(sqlite_db, row)).history_id == "100"


async def test_token_expiry_revocation_and_restart(api, sqlite_db, monkeypatch):
    a = await account(sqlite_db)
    api.queue = [401, {"historyId": "103"}]
    box = ready()
    assert await mailbox_poll.poll_account(a, box) == 0
    assert api.refreshes == 2 and (await reload(sqlite_db, a)).history_id == "103"
    a = await reload(sqlite_db, a)

    async def revoked(_):
        raise gmail_api.TokenRevoked("invalid_grant")

    monkeypatch.setattr(mailbox, "refresh_access", revoked)
    box.expires = 0
    assert await mailbox_poll.poll_account(a, box) == 0
    assert (await reload(sqlite_db, a)).needs_reauth
    assert await gmail_store.load_pollable_accounts() == []


async def test_nonblocking_schedule_and_no_overlap(sqlite_db, monkeypatch):
    slow = await account(sqlite_db)
    fast = await account(sqlite_db, "b")
    gate = asyncio.Event()
    calls = []

    async def run(acc, box):
        calls.append(acc.id)
        if acc.id == slow.id:
            await gate.wait()

    monkeypatch.setattr(poller, "poll_account", run)
    boxes = {}
    await poller.schedule(boxes)
    await boxes[fast.id].task
    await poller.schedule(boxes)
    await boxes[fast.id].task
    gate.set()
    await boxes[slow.id].task
    assert calls.count(slow.id) == 1 and calls.count(fast.id) == 2
    async with sqlite_db() as s:
        await s.execute(update(GmailAccountRow).values(is_active=False))
    await poller.schedule(boxes)
    assert not boxes


async def test_bad_dates_and_history_cannot_advance(api, sqlite_db):
    for date in (None, -1, "x", "9" * 16, True):
        spec = message_parse._format_event("a", {"id": "b", "internalDate": date})
        assert spec["metadata_"]["gmail_internal_date_ms"] is None
    row = await account(sqlite_db)
    for sequence in ([{"historyId": "90"}], [{"historyId": ""}],
                     [{"nextPageToken": "p"}, {"nextPageToken": "p"}]):
        api.queue = list(sequence)
        assert await mailbox_poll.poll_account(row, ready()) == 0
        current = await reload(sqlite_db, row)
        assert current.last_error == "ValueError" and current.history_id == "100"
