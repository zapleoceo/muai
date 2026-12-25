"""Одно неразбираемое письмо не останавливает ящик; кодировка части письма учитывается."""
from __future__ import annotations

import base64
import os

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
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


def _refusal(code: str) -> DBAPIError:
    orig = Exception()
    orig.sqlstate = code
    return DBAPIError("INSERT", {}, orig)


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
    assert decode_text(TEXT.encode("cp1251"), "windows\x001251") == TEXT
    assert decode_text(b"\xff\x00\x81") and "\x00" not in decode_text(b"a\x00b")


@pytest.mark.parametrize(("charset", "text"), [
    ("gb2312", "请在星期五之前付款"), ("shift_jis", "金曜日までにお支払いください"), ("iso-2022-jp", "日本")])
def test_broken_byte_keeps_the_declared_foreign_charset(charset, text):
    decoded = decode_text(text.encode(charset) + b" \xff", charset)
    assert decoded.startswith(text) and "\ufffd" in decoded


def test_broken_byte_in_mostly_latin_foreign_letter():
    text = "Invoice " * 40 + "付款"
    assert decode_text(text.encode("gb2312") + b" \xff", "gb2312") == text + " \ufffd"


def test_broken_byte_does_not_change_cyrillic_letters():
    for declared in ("", "us-ascii", "utf-8", "x-unknown", "windows-1251"):
        assert decode_text(TEXT.encode("cp1251") + b" \x98", declared) == TEXT + " \ufffd"
    assert decode_text(TEXT.encode() * 9 + b"\xd0", "gb2312") == TEXT * 9 + "\ufffd"   # заголовок устарел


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
    box.letters["a"].first_at -= quarantine.PATIENCE_S
    api.queue = [{"history": [added("a")], "historyId": "105"}, 500]
    await poller.poll_account(row, box)
    assert len(await _rows(sqlite_db)) == 1 and (await reload(sqlite_db, row)).history_id == "105"


@pytest.mark.asyncio
async def test_database_fault_spends_no_attempt(api, sqlite_db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 0.0)
    real, faults = poller.insert_events, [_refusal("57P01")] * 9 + [ConnectionResetError()]

    async def insert(specs):
        if specs[0]["source_event_id"].endswith("a") and faults:
            raise faults.pop()
        return await real(specs)

    monkeypatch.setattr(poller, "insert_events", insert)
    row, box = await account(sqlite_db), ready()
    page = {"history": [added("a", "b")], "historyId": "105"}
    api.queue = [page, msg("a"), msg("b")]
    assert await poller.poll_account(row, box) == 1        # соседнее письмо не ждёт
    while faults:
        api.queue = [page, msg("a")]
        await poller.poll_account(row, box)
        assert box.letters["a"].attempts == 0
    assert (await reload(sqlite_db, row)).history_id == "100"
    api.queue = [page, msg("a")]
    assert await poller.poll_account(row, box) == 1        # база ожила: письмо целиком, не заглушка
    rows = await _rows(sqlite_db)
    assert len(rows) == 2 and not any((r.metadata_ or {}).get("quarantine") for r in rows.values())
    assert (await reload(sqlite_db, row)).history_id == "105"


@pytest.mark.asyncio
async def test_letter_that_always_times_out_ends_in_quarantine(api, sqlite_db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 0.0)
    real = poller.insert_events

    async def insert(specs):
        if "quarantine" not in specs[0]["metadata_"]:
            raise _refusal("57014")
        return await real(specs)

    monkeypatch.setattr(poller, "insert_events", insert)
    row, box = await account(sqlite_db), ready()
    for _ in range(quarantine.MAX_ATTEMPTS + 2):           # пик нагрузки: рано сдаваться
        api.queue = [{"history": [added("a")], "historyId": "105"}, msg("a")]
        await poller.poll_account(row, box)
    assert await _rows(sqlite_db) == {}
    box.letters["a"].first_at -= quarantine.PATIENCE_S
    api.queue = [{"history": [added("a")], "historyId": "105"}, msg("a")]
    await poller.poll_account(row, box)
    [stub] = (await _rows(sqlite_db)).values()
    assert stub.metadata_["quarantine"]["message_id"] == "a"
    assert (await reload(sqlite_db, row)).history_id == "105"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["100", None], ids=["history", "first listing"])
async def test_waiting_letter_does_not_repeat_the_full_listing(stored, api, sqlite_db, poison, monkeypatch):  # noqa: F811
    """Письмо находит только полный листинг. Он идёт к сроку письма, а курсор стоит."""
    clock = [1000.0]
    monkeypatch.setattr(poller, "monotonic", lambda: clock[0])
    monkeypatch.setattr(quarantine, "monotonic", lambda: clock[0])
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 30.0)
    row, box = await account(sqlite_db, cursor=stored), poller.Mailbox(credential="a")
    quiet, listing = {"historyId": "105"}, {"messages": [{"id": "bad"}]}
    api.queue = [quiet, listing, msg("bad")]
    await poller.poll_account(row, box)
    for pause in (30, 60, 120, 240):
        for _ in range(2):
            clock[0] += 10
            api.queue = [quiet]                            # только дешёвая история
            await poller.poll_account(row, box)
            held = await reload(sqlite_db, row)
            assert not api.queue and held.history_id == stored and held.last_error == "RecursionError"
        clock[0] += pause - 20
        api.queue = [quiet, listing, msg("bad")]
        await poller.poll_account(row, box)
        assert not api.queue
    assert (await reload(sqlite_db, row)).history_id == "105" and len(await _rows(sqlite_db)) == 1


@pytest.mark.asyncio
async def test_letter_gone_from_the_mailbox_releases_the_cursor(api, sqlite_db, poison):  # noqa: F811
    row, box = await account(sqlite_db), poller.Mailbox(credential="a")
    api.queue = [{"historyId": "105"}, {"messages": [{"id": "bad"}]}, msg("bad")]
    await poller.poll_account(row, box)
    api.queue = [{"historyId": "105"}, {"messages": []}]
    await poller.poll_account(row, box)
    assert not box.letters and (await reload(sqlite_db, row)).history_id == "105"


@pytest.fixture
def broken_download(monkeypatch):
    """Письма из набора не скачиваются никогда: заданная ошибка на каждом."""
    real, bad = poller.fetch_full_messages, {}

    async def fetch(token, ids):
        if ids[0] in bad:
            raise bad[ids[0]]
        return await real(token, ids)

    monkeypatch.setattr(poller, "fetch_full_messages", fetch)
    return bad


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.DecodingError("gzip"),
                                   httpx.RemoteProtocolError("cut")], ids=lambda e: type(e).__name__)
async def test_letter_that_never_downloads_does_not_hold_the_mailbox(
        api, sqlite_db, monkeypatch, broken_download, error):  # noqa: F811
    monkeypatch.setattr(quarantine, "FIRST_PAUSE_S", 0.0)
    broken_download["bad"] = error
    row, box = await account(sqlite_db), ready()
    page = {"history": [added("bad", "good")], "historyId": "105"}
    api.queue = [page, msg("good")]
    assert await poller.poll_account(row, box) == 1            # соседнее письмо сохранено
    for _ in range(quarantine.MAX_ATTEMPTS + 1):
        api.queue = [page]
        await poller.poll_account(row, box)
    assert len(await _rows(sqlite_db)) == 1 and (await reload(sqlite_db, row)).history_id == "100"
    box.letters["bad"].first_at -= quarantine.PATIENCE_S
    api.queue = [page]
    await poller.poll_account(row, box)
    assert len(await _rows(sqlite_db)) == 2 and (await reload(sqlite_db, row)).history_id == "105"


@pytest.mark.asyncio
async def test_broken_network_backs_off_the_mailbox(api, sqlite_db, broken_download):  # noqa: F811
    row, box = await account(sqlite_db), ready()
    broken_download.update({mid: httpx.ReadTimeout("slow") for mid in "abcdef"})
    api.queue = [{"history": [added(*"abcdef")], "historyId": "105"}]
    await poller.poll_account(row, box)
    assert sorted(box.letters) == ["a", "b"] and box.failures == 1      # два обрыва подряд, дальше не пробуем
    box.retry_at = 0
    broken_download.update({mid: httpx.ConnectError("down") for mid in "cdef"})
    api.queue = [{"history": [added(*"abcdef")], "historyId": "105"}]
    await poller.poll_account(row, box)
    assert sorted(box.letters) == ["a", "b"] and box.failures == 2      # нет связи: письма ни при чём
    assert (await reload(sqlite_db, row)).history_id == "100"
