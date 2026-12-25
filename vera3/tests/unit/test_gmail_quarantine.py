"""Одно неразбираемое письмо не останавливает ящик; кодировка части письма учитывается."""
from __future__ import annotations

import base64
import os

import pytest
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.ingest.writer import storable

os.environ.setdefault("GMAIL_CLIENT_ID", "test")
os.environ.setdefault("GMAIL_CLIENT_SECRET", "test")

from ingestor_gmail import poller, quarantine  # noqa: E402
from ingestor_gmail.charset import decode_text  # noqa: E402
from ingestor_gmail.message_parse import _extract_text  # noqa: E402
from test_gmail_incremental import (  # noqa: E402, F401
    account,
    added,
    api,
    msg,
    ready,
    reload,
)

TEXT = "Оплатите счёт до пятницы, спасибо"


def _part(data: bytes, content_type: str, mime: str = "text/plain") -> dict:
    return {"mimeType": mime, "headers": [{"name": "Content-Type", "value": content_type}],
            "body": {"data": base64.urlsafe_b64encode(data).decode().rstrip("=")}}


@pytest.mark.parametrize("charset", ["windows-1251", "koi8-r", "utf-16", "utf-8", "iso-8859-5"])
def test_declared_charset_is_used(charset):
    body = _part(TEXT.encode(charset), f'text/plain; charset="{charset}"')
    assert _extract_text({"mimeType": "multipart/alternative", "parts": [body]}) == TEXT


def test_html_part_in_old_charset():
    page = _part(f"<p>{TEXT}</p>".encode("cp1251"), "text/html; charset=windows-1251", "text/html")
    assert TEXT in _extract_text(page)


def test_wrong_or_missing_charset_has_a_safe_fallback():
    assert decode_text(TEXT.encode(), "windows-1251") == TEXT       # уже UTF-8, заголовок устарел
    assert decode_text(TEXT.encode("cp1251")) == TEXT
    assert decode_text(TEXT.encode("cp1251"), "x-unknown") == TEXT
    assert decode_text(TEXT.encode() * 9 + b"\xd0") == TEXT * 9 + "\ufffd"
    assert decode_text("日本".encode("iso-2022-jp"), "iso-2022-jp") == "日本"
    assert decode_text(b"\xff\x00\x81") and "\x00" not in decode_text(b"a\x00b")


def test_writer_drops_what_postgres_refuses():
    assert storable({"a": "x\x00y", "b": ["\ud800"], "n": 1}) == {"a": "xy", "b": ["?"], "n": 1}


async def _rows(db):
    async with db() as s:
        return {r.source_event_id.rsplit(":", 1)[-1]: r for r in await s.scalars(select(EventRow))}


@pytest.fixture
def poison(monkeypatch):
    """Письмо `bad` разбор не переживает, остальные проходят."""
    real = poller._format_event

    def parse(email, message):
        if message["id"] == "bad":
            raise RecursionError("текст письма")
        return real(email, message)

    monkeypatch.setattr(poller, "_format_event", parse)
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 0.0)


@pytest.mark.asyncio
async def test_poison_letter_goes_to_quarantine_and_the_mailbox_moves_on(api, sqlite_db, poison, caplog):  # noqa: F811
    row, box = await account(sqlite_db), ready()
    page = {"history": [added("bad", "good")], "historyId": "105"}
    letter = msg("bad")
    letter["payload"]["headers"].append({"name": "From", "value": "Банк <bank@example.invalid>"})
    api.queue = [page, letter, msg("good")]
    assert await poller.poll_account(row, box) == 1       # соседнее письмо сохранено сразу
    held = await reload(sqlite_db, row)
    assert held.history_id == "100" and held.last_error == "RecursionError"

    for _ in range(quarantine.MAX_ATTEMPTS - 1):
        api.queue = [page, letter]
        await poller.poll_account(row, box)
    moved = await reload(sqlite_db, row)
    assert moved.history_id == "105" and not moved.last_error and not box.letters
    rows = await _rows(sqlite_db)
    [stub] = [r for r in rows.values() if (r.metadata_ or {}).get("quarantine")]
    assert stub.metadata_["quarantine"] == {"reason": "RecursionError", "attempts": 5, "message_id": "bad"}
    assert "bank@example.invalid" in stub.content_text and len(rows) == 2
    assert "текст письма" not in caplog.text and "bank@" not in caplog.text

    api.queue = [page]                                    # заглушка держит ключ письма
    assert await poller.poll_account(moved, box) == 0


@pytest.mark.asyncio
async def test_letter_waits_for_its_pause_without_blocking(api, sqlite_db, poison, monkeypatch):  # noqa: F811
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 60.0)
    row, box = await account(sqlite_db), ready()
    api.queue = [{"history": [added("bad")], "historyId": "105"}, msg("bad")]
    await poller.poll_account(row, box)
    api.queue = [{"history": [added("bad", "new")], "historyId": "106"}, msg("new")]
    assert await poller.poll_account(row, box) == 1 and not api.queue
    assert (await reload(sqlite_db, row)).history_id == "100"


@pytest.mark.asyncio
async def test_google_refusal_is_not_quarantined_quickly(api, sqlite_db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 0.0)
    row, box = await account(sqlite_db), ready()
    for _ in range(quarantine.MAX_ATTEMPTS + 2):
        api.queue = [{"history": [added("a")], "historyId": "105"}, 500]
        await poller.poll_account(row, box)
    assert await _rows(sqlite_db) == {} and (await reload(sqlite_db, row)).history_id == "100"
    box.letters["a"].first_at -= quarantine.HTTP_PATIENCE_S
    api.queue = [{"history": [added("a")], "historyId": "105"}, 500]
    await poller.poll_account(row, box)
    assert len(await _rows(sqlite_db)) == 1 and (await reload(sqlite_db, row)).history_id == "105"
