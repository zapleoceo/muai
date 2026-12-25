"""После подключения юзербот дочитывает пропущенное: без дублей, без дыр, без остановки на одном чате."""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import ChannelPrivateError, FloodWaitError
from vera_shared.ingest import insert_events
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")
os.environ.setdefault("TELEGRAM_PHONE", "+10000000000")

from ingestor_telegram import catchup, catchup_store  # noqa: E402

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
SLOT = SimpleNamespace(id="primary")


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) > 200:
            raise AssertionError("endless loop")

    monkeypatch.setattr(catchup.asyncio, "sleep", sleep)
    return slept


def _ago(**kw) -> datetime:
    return (utc_naive_now() - timedelta(**kw)).replace(tzinfo=UTC)


def _dialog(chat_id: int, messages: list, *, pinned=False, kind="user", title="chat"):
    top = messages[-1] if messages else None
    return SimpleNamespace(
        id=chat_id, input_entity=chat_id, name=title, pinned=pinned, message=top,
        date=top.date if top else None, entity=SimpleNamespace(username=None),
        is_user=kind == "user", is_group=kind == "group")


def _message(msg_id: int, **ago):
    return SimpleNamespace(id=msg_id, date=_ago(**ago))


class Client:
    def __init__(self, dialogs: dict[int, list], failures: dict[int, list] | None = None, **kinds):
        self.dialogs = [_dialog(cid, msgs, **kinds.get(f"c{cid}", {})) for cid, msgs in dialogs.items()]
        self.messages, self.failures, self.reads, self.listed = dialogs, failures or {}, [], 0

    def is_connected(self):
        return True

    async def iter_dialogs(self):
        for dialog in self.dialogs:
            self.listed += 1
            yield dialog

    async def iter_messages(self, chat, *, limit, reverse, wait_time, offset_date=None, min_id=0):
        assert reverse
        self.reads.append(chat)
        if self.failures.get(chat):
            raise self.failures[chat].pop(0)
        wanted = [m for m in self.messages[chat] if m.id > min_id
                  and (offset_date is None or m.date.replace(tzinfo=None) >= offset_date)]
        for message in wanted[:limit]:
            yield message


def _saver(stored: list):
    async def save(message):
        stored.append(message.id)
        return True
    return save


async def _event(key: str, **ago) -> None:
    await insert_events([{"source": "telegram", "source_event_id": key, "account": "userbot",
                          "content_text": "x", "occurred_at": _ago(**ago).replace(tzinfo=None)}])


async def test_only_unknown_messages_after_the_floor_are_saved():
    await _event("tg:5:2", minutes=5)
    client = Client({5: [_message(1, hours=3), _message(2, minutes=5), _message(3, minutes=2)],
                     6: [_message(9, days=30)]})
    stored = []
    result = await catchup.read_missed(client, "primary", utc_naive_now() - timedelta(minutes=20), _saver(stored))
    assert (result, stored, client.reads) == ((1, 1), [3], [5])


async def test_long_dialog_is_read_to_the_end_in_turns(monkeypatch):
    monkeypatch.setattr(catchup, "CHUNK", 2)
    client = Client({-7: [_message(i, minutes=10) for i in range(1, 6)], 5: [_message(50, minutes=1)]},
                    **{"c-7": {"kind": "group"}})
    stored = []
    await catchup.read_missed(client, "primary", utc_naive_now() - timedelta(hours=1), _saver(stored))
    assert stored == [50, 1, 2, 3, 4, 5]   # люди раньше групп, хвост группы не потерян


async def test_flood_wait_and_closed_chat_do_not_stop_the_others(pauses):
    client = Client({1: [_message(1, minutes=1)], 2: [_message(2, minutes=1)], 3: [_message(3, minutes=1)]},
                    {1: [FloodWaitError(None, capture=90)], 2: [ChannelPrivateError(None)] * 9})
    stored = []
    await catchup.read_missed(client, "primary", utc_naive_now() - timedelta(hours=1), _saver(stored))
    assert stored == [1, 3]
    assert 91 in pauses and client.reads.count(2) == catchup.DIALOG_ATTEMPTS


async def test_dialog_listing_stops_after_old_ones_but_not_on_pinned():
    dialogs = {1: [_message(1, days=300)], 2: [_message(2, minutes=1)]}
    dialogs |= {i: [_message(i, days=3)] for i in range(10, 60)}
    client = Client(dialogs, c1={"pinned": True})
    found = await catchup.active_dialogs(client, utc_naive_now() - timedelta(hours=1))
    assert [d.id for d in found] == [2] and client.listed == 2 + catchup.STALE_STREAK


async def test_service_chat_with_login_codes_is_never_opened():
    client = Client({777000: [_message(1, minutes=1)]})
    assert await catchup.active_dialogs(client, utc_naive_now() - timedelta(hours=1)) == []


async def test_sweep_opens_only_dialogs_with_unknown_top():
    await _event("tg:5:2", minutes=5)
    client = Client({5: [_message(2, minutes=5)], 6: [_message(3, minutes=5)]})
    stored = []
    await catchup.read_missed(client, "primary", utc_naive_now() - timedelta(hours=1), _saver(stored), sweep=True)
    assert (stored, client.reads) == ([3], [6])


async def test_first_start_continues_from_the_last_stored_message():
    await _event("tg:5:2", hours=2)
    floor = await catchup.starting_floor(SLOT)
    assert abs(floor - (utc_naive_now() - timedelta(hours=2) - catchup.OVERLAP)) < timedelta(seconds=5)
    # живое сообщение пришло раньше дочитки: отметка уже записана и не сдвигается за дыру
    await _event("tg:5:9", seconds=1)
    assert await catchup.starting_floor(SLOT) - floor < timedelta(seconds=5)


async def test_new_account_does_not_pull_its_history():
    floor = await catchup.starting_floor(SimpleNamespace(id="a" * 16))
    assert utc_naive_now() - floor < catchup.OVERLAP + timedelta(seconds=5)


async def test_long_outage_is_bounded_and_reported(caplog):
    await catchup_store.save_mark("primary", utc_naive_now() - timedelta(days=30))
    floor = await catchup.starting_floor(SLOT)
    assert utc_naive_now() - floor < catchup.MAX_AGE + timedelta(seconds=5)
    assert "needs a backfill" in caplog.text


async def test_mark_moves_only_after_a_complete_pass(monkeypatch):
    old = utc_naive_now() - timedelta(hours=1)
    await catchup_store.save_mark("primary", old)
    seen = []

    async def read(*_a, **_kw):
        seen.append(await catchup_store.load_mark("primary"))
        if len(seen) == 1:
            raise ConnectionError
        return 1, 1

    monkeypatch.setattr(catchup, "read_missed", read)
    job = catchup.Catchup(Client({}), SLOT, AsyncMock())
    await job.prepare()
    await job._pass(old)
    assert seen == [old, old]
    assert await catchup_store.load_mark("primary") > old + timedelta(minutes=59)


async def test_mark_waits_for_a_message_kept_only_in_memory():
    old = utc_naive_now() - timedelta(hours=1)
    await catchup_store.save_mark("primary", old)
    await catchup.Catchup(Client({}), SLOT, AsyncMock(), hold=lambda: True)._mark(utc_naive_now())
    assert await catchup_store.load_mark("primary") == old
