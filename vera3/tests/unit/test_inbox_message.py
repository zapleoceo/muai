"""Synthetic private messages only. Source requests use an in-memory transport."""
from __future__ import annotations

import base64

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.inbox import mail_parts
from test_inbox_dispatch import add, event
from vera_shared.crypto import encrypt
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.inbox import media_source

pytestmark = pytest.mark.asyncio
ROOT = "/console/api/inbox/"
PHOTO = b"\xff\xd8\xffsynthetic"
TG = {"chat_id": 14, "chat_type": "user", "msg_id": 53, "media_kind": "photo"}


def telegram(ident=1, **meta):
    item = event(ident, meta={**TG, **meta}, account="userbot")
    item.source_event_id = f"tg:14:{52 + ident}"
    return item


def stub(monkeypatch, handler):
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda: httpx.MockTransport(handler))


async def test_owner_full_text_transcript_and_private_photo(sqlite_db, monkeypatch):
    item = telegram()
    item.content_text = "строка " * 690 + "конец https://cdn.invalid/file?sig=private-signed"
    item.transcript_text = "Текст token=private-transcript"
    await add(sqlite_db, item)
    called = []

    def source(request):
        called.append(request.url.path)
        assert request.headers["X-Internal-Secret"]
        assert b'"chat_id":14' in request.content and b'"msg_id":53' in request.content
        return httpx.Response(200, json={"mime": "image/jpeg", "b64": base64.b64encode(PHOTO).decode()})

    stub(monkeypatch, source)
    async with client(console_app()) as c:
        result = await c.get(ROOT + "1/message")
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert "конец" in result.json()["text"] and "Текст" in result.json()["transcript"]
        assert result.json()["attachments"][0]["image"] and called == []
        assert all(word not in result.text for word in ("private-", "tg:14", "chat_id", "msg_id", "b64"))
        file = await c.get(ROOT + "1/files/0")
        assert file.content == PHOTO and file.headers["content-type"] == "image/jpeg"
        assert file.headers["cache-control"] == "no-store"
        assert file.headers["x-content-type-options"] == "nosniff"
        assert (await c.get(ROOT + "1/files/1")).status_code == 404
        assert (await c.get(ROOT + "1/files/-1")).status_code == 404
        assert called == ["/media/download"]


async def test_every_read_checks_visibility_and_owner(sqlite_db, monkeypatch):
    await add(sqlite_db, telegram(), event(2, status="hidden"), event(3, meta={"direction": "sent"}),
              event(4, source="vera_chat", meta={"role": "user", "private": False}),
              event(5, source="slack"), event(6, source="unknown"))
    stub(monkeypatch, lambda req: pytest.fail("No source reads"))
    app = console_app()
    async with client(app, signed_in=False) as c:
        for path in ("message", "files/0"):
            assert (await c.get(ROOT + "1/" + path)).status_code == 401
    async with client(app) as c:
        for path in ("message", "files/0"):
            forbidden = await c.get(ROOT + "1/" + path, headers={"Sec-Fetch-Site": "cross-site"})
            assert forbidden.status_code == 403
            for ident in (0, 2, 3, 4, 5, 6, 7, 2**63):
                assert (await c.get(f"{ROOT}{ident}/{path}")).status_code == 404


async def test_telegram_file_uses_its_original_name_and_safe_failure(sqlite_db, monkeypatch):
    await add(sqlite_db, telegram(media_kind="document"), telegram(2, msg_id=42))
    reads = []

    def source(request):
        reads.append(request.url.path)
        if request.url.path.endswith("/info"):
            return httpx.Response(200, json={"name": "План.pdf", "size": 7, "mime": "application/pdf"})
        return httpx.Response(403, text="private-source-error")

    stub(monkeypatch, source)
    async with client(console_app()) as c:
        descriptor = (await c.get(ROOT + "1/message")).json()["attachments"][0]
        assert descriptor["name"] == "План.pdf" and not descriptor["image"]
        assert reads == ["/media/info"]
        failure = await c.get(ROOT + "1/files/0")
        assert failure.status_code == 502 and "private-source-error" not in failure.text
        assert (await c.get(ROOT + "2/message")).json()["attachments"][0]["problem"]
        assert (await c.get(ROOT + "2/files/0")).status_code == 404
        assert reads == ["/media/info", "/media/download"]


@pytest.mark.parametrize("scoped", [False, True])
async def test_gmail_only_resolves_parts_of_the_visible_message(sqlite_db, monkeypatch, scoped):
    from vera_shared.ingest.gmail_ids import event_key

    account = "inbox@example.invalid"
    item = event(1, source="gmail", account=account)
    if scoped:
        item.source_event_id = event_key(account, item.source_event_id)
    await add(sqlite_db, item,
              GmailAccountRow(email=account, refresh_token_enc=encrypt("synthetic")))
    monkeypatch.setattr(mail_parts.oauth, "CLIENT_ID", "demo")
    monkeypatch.setattr(mail_parts.oauth, "CLIENT_SECRET", "fixture")
    reads = []

    def source(req):
        if req.url.host == "oauth2.googleapis.com":
            assert req.method == "POST"
            return httpx.Response(200, json={"access_token": "synthetic"})
        assert req.url.host == "gmail.googleapis.com" and req.method == "GET"
        assert req.headers["Authorization"] == "Bearer synthetic"
        reads.append(req.url.path)
        if req.url.path.endswith("/1/attachments/part-ref"):
            return httpx.Response(200, json={"data": "ZmlsZQ"})
        assert req.url.path.endswith("/messages/1")
        return httpx.Response(200, json={"id": "1", "payload": {"parts": [
            {"mimeType": "text/plain", "body": {"data": "aGk"}},
            {"mimeType": "multipart/mixed", "parts": [
                {"filename": "Report.pdf", "mimeType": "application/pdf",
                 "body": {"attachmentId": "part-ref", "size": 4}},
                {"filename": "logo.jpg", "mimeType": "image/jpeg",
                 "body": {"data": base64.urlsafe_b64encode(PHOTO).decode()}},
            ]}]}})

    stub(monkeypatch, source)
    async with client(console_app()) as c:
        result = await c.get(ROOT + "1/message")
        assert [f["name"] for f in result.json()["attachments"]] == ["Report.pdf", "logo.jpg"]
        assert "part-ref" not in result.text and account not in result.text and len(reads) == 1
        file = await c.get(ROOT + "1/files/0")
        assert file.content == b"file" and file.headers["content-disposition"].endswith("Report.pdf")
        assert file.headers["content-type"] == "application/octet-stream"
        assert (await c.get(ROOT + "1/files/1")).content == PHOTO
        assert (await c.get(ROOT + "1/files/2")).status_code == 404


async def test_missing_signed_or_unsafe_files_never_become_external_links(sqlite_db, monkeypatch):
    await add(sqlite_db, event(1, source="whatsapp", content_extra={"attachments": [
        {"name": "Отчёт.pdf", "url": "https://example.invalid/a?token=untrusted"},
        {"name": "unsafe.png", "mime": "image/png", "b64": "PGh0bWw+"},
        {"name": "large", "size": media_source.MAX_BYTES + 1, "b64": "aGk="},
        {"name": "https://example.invalid/key", "b64": "bad*"},
    ]}), event(2, source="gmail"), event(3, source="manual"))
    stub(monkeypatch, lambda req: pytest.fail("No source reads"))
    async with client(console_app()) as c:
        response = await c.get(ROOT + "1/message")
        assert "example.invalid" not in response.text and "untrusted" not in response.text
        assert response.json()["attachments"][0]["problem"]
        for pos, status in enumerate((404, 415, 404, 502)):
            assert (await c.get(ROOT + f"1/files/{pos}")).status_code == status
        assert (await c.get(ROOT + "2/message")).json()["problem"]
        assert (await c.get(ROOT + "3/message")).json()["attachments"] == []


async def test_revoked_mailbox_and_missing_source_keep_full_text(sqlite_db, monkeypatch):
    account = "disabled@example.invalid"
    await add(sqlite_db, event(1, source="gmail", account=account),
              GmailAccountRow(email=account, refresh_token_enc=encrypt("demo"), needs_reauth=True),
              telegram(2, msg_id=54), event(3, source="manual", content_extra={"attachments": {}}))
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    stub(monkeypatch, lambda req: pytest.fail("No source reads"))
    async with client(console_app()) as c:
        detail = (await c.get(ROOT + "1/message")).json()
        assert detail["text"] == "private 1" and detail["problem"]
        assert (await c.get(ROOT + "2/message")).json()["attachments"][0]["problem"]
        assert (await c.get(ROOT + "3/message")).json()["attachments"] == []


async def test_no_source_error_or_large_payload_in_reply(sqlite_db, monkeypatch):
    await add(sqlite_db, telegram())
    stub(monkeypatch, lambda req: httpx.Response(200, json={"error": "private-origin-detail"}))
    async with client(console_app()) as c:
        response = await c.get(ROOT + "1/files/0")
        assert response.status_code == 502 and "private-origin-detail" not in response.text
    monkeypatch.setattr(media_source, "MAX_BYTES", 1)
    for encoded in (None, "", "YWJj", "YWJjZA=="):
        with pytest.raises(media_source.Unavailable):
            media_source.decode(encoded)
