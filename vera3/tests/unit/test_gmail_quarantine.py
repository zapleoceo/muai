"""Gmail: битое письмо уходит в карантин и не держит ящик; кодировка части учитывается.

До 25.12.2026 исключение разбора одного письма роняло прогон ящика: курсор
не двигался, и это письмо при каждом опросе снова останавливало весь ящик.
А тело любой части читалось как UTF-8 с `errors="ignore"`: письмо в
windows-1251 приходило без кириллицы.
"""
from __future__ import annotations

import base64
import os
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import GmailAccountRow, GmailQuarantineRow

os.environ.setdefault("GMAIL_CLIENT_ID", "test")
os.environ.setdefault("GMAIL_CLIENT_SECRET", "test")

from ingestor_gmail import gmail_api, message_parse, poller

START = datetime(2026, 5, 1)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def good(mid: str) -> dict:
    return {"id": mid, "payload": {
        "mimeType": "text/plain",
        "headers": [{"name": "Date", "value": "Fri, 1 May 2026 12:00:00 +0200"},
                    {"name": "Content-Type", "value": 'text/plain; charset="windows-1251"'}],
        "body": {"data": _b64("Счёт на оплату".encode("cp1251"))}}}


def broken(mid: str) -> dict:
    # Заголовок без имени: `_format_event` падает на разборе.
    return {"id": mid, "payload": {"headers": [{"value": "x"}]}}


class Transport:
    def __init__(self):
        self.queue: list = []

    def __call__(self, req):
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "fixture", "expires_in": 3600})
        return httpx.Response(200, json=self.queue.pop(0))


@pytest.fixture
def api(monkeypatch):
    stub = Transport()
    cls = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: cls(transport=httpx.MockTransport(stub), **kw))
    monkeypatch.setattr(poller, "decrypt", lambda _: "fake")
    monkeypatch.setattr(gmail_api, "FULL_INTERVAL", 0)
    return stub


async def _account(db) -> GmailAccountRow:
    async with db() as s:
        row = GmailAccountRow(email="a@example.invalid", refresh_token_enc="a",
                              last_polled_at=START, history_id="100")
        s.add(row)
    return row


def _ready() -> poller.Mailbox:
    return poller.Mailbox(credential="a", reconcile_at=float("inf"))


def _page(*ids: str) -> dict:
    return {"historyId": "105",
            "history": [{"messagesAdded": [{"message": {"id": i}} for i in ids]}]}


@pytest.mark.asyncio
async def test_broken_letter_goes_to_quarantine_and_mailbox_moves_on(api, sqlite_db):
    acc = await _account(sqlite_db)
    api.queue = [_page("bad", "ok"), broken("bad"), good("ok")]
    assert await poller.poll_account(acc, _ready()) == 1
    async with sqlite_db() as s:
        stored = await s.get(GmailAccountRow, acc.id)
        assert stored.history_id == "105" and stored.last_error is None
        [row] = list(await s.scalars(select(GmailQuarantineRow)))
        assert (row.account_id, row.message_id, row.stage, row.reason, row.attempts) == (
            acc.id, "bad", "parse", "KeyError", 1)
        [event] = list(await s.scalars(select(EventRow)))
        assert "Счёт на оплату" in event.content_text

    # Повторная встреча того же письма — счётчик, а не вторая строка.
    acc = await _reload(sqlite_db, acc)
    api.queue = [{"historyId": "106", "history": [
        {"messagesAdded": [{"message": {"id": "bad"}}]}]}, broken("bad")]
    assert await poller.poll_account(acc, _ready()) == 0
    async with sqlite_db() as s:
        [row] = list(await s.scalars(select(GmailQuarantineRow)))
        assert row.attempts == 2
        assert (await s.get(GmailAccountRow, acc.id)).history_id == "106"


@pytest.mark.asyncio
async def test_without_quarantine_the_letter_holds_the_cursor(api, sqlite_db, monkeypatch):
    """Нет таблицы (миграция 136 не накачена) — письмо не теряется, курсор стоит."""
    acc = await _account(sqlite_db)

    async def missing(*_a, **_kw):
        raise RuntimeError("no such table")

    monkeypatch.setattr(poller, "quarantine_message", missing)
    api.queue = [_page("bad"), broken("bad")]
    assert await poller.poll_account(acc, _ready()) == 0
    stored = await _reload(sqlite_db, acc)
    assert stored.history_id == "100" and stored.last_error == "KeyError"


async def _reload(db, row):
    async with db() as s:
        return await s.get(GmailAccountRow, row.id)


def test_declared_charset_is_used():
    part = {"mimeType": "text/plain",
            "headers": [{"name": "Content-Type", "value": "text/plain; charset=KOI8-R"}],
            "body": {"data": _b64("Привет".encode("koi8-r"))}}
    assert message_parse.part_charset(part) == "koi8-r"
    assert message_parse._extract_text({"mimeType": "multipart/alternative",
                                        "parts": [part]}) == "Привет"


def test_decode_body_fallbacks():
    assert message_parse.decode_body("тест".encode(), None) == "тест"
    # Неизвестная кодировка — как неуказанная.
    assert message_parse.decode_body("тест".encode(), "x-unknown-8bit") == "тест"
    # Заявлен UTF-8, а байты в cp1251: битое видно как «�», а не исчезает.
    assert "\ufffd" in message_parse.decode_body("тест".encode("cp1251"), "utf-8")
    # NUL PostgreSQL не примет — убираем.
    assert message_parse.decode_body(b"a\x00b", "utf-8") == "ab"


def test_nul_in_header_is_dropped():
    spec = message_parse._format_event("a@example.invalid", {
        "id": "n", "payload": {"headers": [{"name": "Subject", "value": "a\x00b"}]}})
    assert spec["metadata_"]["subject"] == "ab"
