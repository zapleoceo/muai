"""Telegram: дочитка пропущенного после подключения и буфер несохранённого на диске.

`StringSession` не хранит состояние обновлений, поэтому после рестарта или
переподключения Telegram не досылает пропущенное. А сообщение, которое живой
путь не смог записать за две попытки, раньше терялось.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")
os.environ.setdefault("TELEGRAM_PHONE", "+10000000000")

from ingestor_telegram import catch_up  # noqa: E402

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
SINCE = datetime(2026, 12, 25, 10, 0)


@pytest.fixture
def buffer_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_PENDING_DIR", str(tmp_path / "pending"))
    return tmp_path / "pending"


def _iter(items):
    async def gen(*_a, **_kw):
        for item in items:
            yield item
    return gen


def _m(msg_id, minutes_ago):
    return SimpleNamespace(id=msg_id, date=NOW - timedelta(minutes=minutes_ago))


def test_buffer_survives_as_file_and_skips_broken_lines(buffer_dir):
    assert catch_up.remember_unsaved("primary", -100, 7)
    assert catch_up.remember_unsaved("primary", 42, "8")
    with (buffer_dir / "primary.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{битая строка\n")
    assert not catch_up.remember_unsaved("primary", None, 9)
    entries = catch_up.load_unsaved("primary")
    assert [(e["chat_id"], e["msg_id"]) for e in entries] == [(-100, 7), (42, 8)]
    # В буфере только номера, без текста.
    assert set(entries[0]) == {"chat_id", "msg_id", "at"}


def test_slot_name_cannot_escape_the_buffer_dir(buffer_dir):
    assert catch_up.remember_unsaved("../../etc", 1, 1)
    assert [p.name for p in buffer_dir.iterdir()] == ["______etc.jsonl"]


@pytest.mark.asyncio
async def test_drain_saves_keeps_failures_and_drops_deleted(buffer_dir):
    for chat, number in ((1, 10), (2, 20), (3, 30)):
        catch_up.remember_unsaved("s1", chat, number)
    found = {(1, 10): SimpleNamespace(id=10), (2, 20): SimpleNamespace(id=20)}

    async def get_messages(chat, ids):
        return found.get((chat, ids))

    saved = []

    async def save(msg):
        if msg.id == 20:
            raise ConnectionError("db down")
        saved.append(msg.id)

    client = SimpleNamespace(get_messages=get_messages)
    assert await catch_up.drain_unsaved(client, "s1", save) == 2  # 10 сохранено, 30 удалено
    assert saved == [10]
    assert [(e["chat_id"], e["msg_id"]) for e in catch_up.load_unsaved("s1")] == [(2, 20)]

    # База вернулась — буфер пустеет, файла больше нет.
    async def ok(msg):
        saved.append(msg.id)

    assert await catch_up.drain_unsaved(client, "s1", ok) == 1
    assert not (buffer_dir / "s1.jsonl").exists()


@pytest.mark.asyncio
async def test_drain_keeps_lines_appended_while_it_runs(buffer_dir):
    catch_up.remember_unsaved("s2", 1, 1)

    async def get_messages(chat, ids):
        # Пока идёт разбор, живой путь откладывает ещё одно сообщение.
        catch_up.remember_unsaved("s2", 5, 5)
        return SimpleNamespace(id=ids)

    await catch_up.drain_unsaved(SimpleNamespace(get_messages=get_messages), "s2", AsyncMock())
    assert [(e["chat_id"], e["msg_id"]) for e in catch_up.load_unsaved("s2")] == [(5, 5)]


@pytest.mark.asyncio
async def test_catch_up_reads_only_new_messages_of_recent_dialogs(buffer_dir, monkeypatch):
    dialogs = [
        SimpleNamespace(id=-1, entity="pinned-old", pinned=True, date=NOW - timedelta(days=3)),
        SimpleNamespace(id=10, entity="fresh", pinned=False, date=NOW - timedelta(minutes=5)),
        SimpleNamespace(id=20, entity="other", pinned=False, date=NOW - timedelta(minutes=30)),
        SimpleNamespace(id=30, entity="stale", pinned=False, date=NOW - timedelta(hours=5)),
    ]
    history = {"fresh": [_m(3, 5), _m(2, 60), _m(1, 300)],
               "other": [_m(9, 30)],
               "stale": [_m(99, 300)]}
    asked = []

    def iter_messages(entity, limit):
        asked.append(entity)
        return _iter(history[entity])()

    saved = []

    async def save(msg):
        if msg.id == 9:
            raise ConnectionError("db down")
        saved.append(msg.id)

    client = SimpleNamespace(iter_dialogs=_iter(dialogs), iter_messages=iter_messages)
    monkeypatch.setattr(catch_up.asyncio, "sleep", AsyncMock())
    read = await catch_up.catch_up_missed(client, SINCE, save, "primary")
    assert read == 3
    assert saved == [3, 2]
    assert asked == ["fresh", "other"]  # старые диалоги не читаются
    # Несохранённое при дочитке — в буфер.
    assert [(e["chat_id"], e["msg_id"]) for e in catch_up.load_unsaved("primary")] == [(20, 9)]


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_catch_up_starts_from_last_received_minus_overlap():
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    floor = now - timedelta(hours=catch_up.CATCHUP_MAX_H)
    since = await catch_up.catch_up_since("userbot")
    assert abs((since - floor).total_seconds()) < 5  # событий нет — край окна

    last = now - timedelta(minutes=30)
    async with get_session() as s:
        s.add(EventRow(source="telegram", source_event_id="tg:1:1", account="userbot",
                       occurred_at=last, received_at=last))
        s.add(EventRow(source="telegram", source_event_id="tg:x:1", account="tg:other",
                       occurred_at=now, received_at=now))
    since = await catch_up.catch_up_since("userbot")
    assert since == last - timedelta(minutes=catch_up.CATCHUP_OVERLAP_MIN)


@pytest.mark.asyncio
async def test_cached_me_asks_profile_once_and_passes_the_rest():
    me = SimpleNamespace(id=1)
    calls = []

    class Client:
        get_me = AsyncMock(return_value=me)
        marker = "raw"

        async def __call__(self, request):
            calls.append(request)
            return "answer"

    wrapped = catch_up.CachedMe(Client())
    assert await wrapped.get_me() is me and await wrapped.get_me() is me
    assert Client.get_me.await_count == 1
    assert wrapped.marker == "raw"
    assert await wrapped("request") == "answer" and calls == ["request"]


@pytest.mark.asyncio
async def test_failed_live_save_goes_to_disk(buffer_dir, monkeypatch):
    """Проводка в `listen`: две неудачные попытки — номер сообщения на диск."""
    from ingestor_telegram import userbot

    handlers = []

    class FakeClient:
        def __init__(self, *_a):
            pass

        def on(self, _event):
            def register(fn):
                handlers.append(fn)
                return fn
            return register

        async def connect(self):
            raise ConnectionError("stop after registering handlers")

        async def disconnect(self):
            return None

    monkeypatch.setattr(userbot, "TelegramClient", FakeClient)
    monkeypatch.setattr(userbot, "StringSession", lambda s: s)
    monkeypatch.setattr(userbot, "decrypt", lambda s: s)
    monkeypatch.setattr(userbot, "save_message", AsyncMock(side_effect=ConnectionError("db")))
    slot = SimpleNamespace(id="primary", encrypted="x")
    with pytest.raises(ConnectionError):
        await userbot.TelegramReceivers().listen(slot)
    [on_new] = handlers
    await on_new(SimpleNamespace(chat_id=-1005, message=SimpleNamespace(id=77)))
    assert [(e["chat_id"], e["msg_id"]) for e in catch_up.load_unsaved("primary")] == [(-1005, 77)]
