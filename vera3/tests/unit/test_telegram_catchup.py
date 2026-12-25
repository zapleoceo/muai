"""После подключения юзербот дочитывает пропущенное: без дублей, без дыр, без остановки на одном чате."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import (
    ChannelBannedError,
    ChannelPrivateError,
    ChannelPublicGroupNaError,
    ChatAdminRequiredError,
    FloodWaitError,
    ServerError,
    TimedOutError,
    UserBannedInChannelError,
)
from vera_shared.ingest import insert_events
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")
os.environ.setdefault("TELEGRAM_PHONE", "+10000000000")

from ingestor_telegram import (  # noqa: E402
    catchup,
    catchup_lag,
    catchup_read,
    catchup_store,
)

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

    async def iter_messages(self, chat, *, limit, reverse=False, wait_time=None, offset_date=None, min_id=0):
        self.reads.append(chat)
        if self.failures.get(chat):
            raise self.failures[chat].pop(0)
        wanted = [m for m in self.messages[chat] if m.id > min_id
                  and (offset_date is None or m.date.replace(tzinfo=None) >= offset_date)]
        for message in (wanted if reverse else wanted[::-1])[:limit]:
            yield message


def _saver(stored: list):
    async def save(message):
        stored.append(message.id)
        return True
    return save


async def _read(client, stored, **ago):
    floor = utc_naive_now() - timedelta(**(ago or {"hours": 1}))
    return await catchup_read.read_missed(client, "primary", lambda _c: floor, floor, _saver(stored), set())


async def _event(key: str, **ago) -> None:
    await insert_events([{"source": "telegram", "source_event_id": key, "account": "userbot",
                          "content_text": "x", "occurred_at": _ago(**ago).replace(tzinfo=None)}])


async def test_only_unknown_messages_after_the_floor_are_saved():
    await _event("tg:5:2", minutes=5)
    client = Client({5: [_message(1, hours=3), _message(2, minutes=5), _message(3, minutes=2)],
                     6: [_message(9, days=30)]})
    stored = []
    result = await _read(client, stored, minutes=20)
    assert (result, stored, client.reads) == (1, [3], [5])


async def test_long_dialog_is_read_to_the_end_in_turns(monkeypatch):
    monkeypatch.setattr(catchup_read, "CHUNK", 2)
    client = Client({-7: [_message(i, minutes=10) for i in range(1, 6)], 5: [_message(50, minutes=1)]},
                    **{"c-7": {"kind": "group"}})
    stored = []
    await _read(client, stored)
    assert stored == [50, 1, 2, 3, 4, 5]   # люди раньше групп, хвост группы не потерян


async def test_flood_wait_and_closed_chat_do_not_stop_the_others(pauses):
    client = Client({1: [_message(1, minutes=1)], 2: [_message(2, minutes=1)], 3: [_message(3, minutes=1)]},
                    {1: [FloodWaitError(None, capture=90)], 2: [ChannelPrivateError(None)] * 9})
    stored = []
    await _read(client, stored)
    assert stored == [1, 3]
    assert 91 in pauses and client.reads.count(2) == 1


async def test_dialog_listing_stops_after_old_ones_but_not_on_pinned():
    dialogs = {1: [_message(1, days=300)], 2: [_message(2, minutes=1)]}
    dialogs |= {i: [_message(i, days=3)] for i in range(10, 60)}
    client = Client(dialogs, c1={"pinned": True})
    found = await catchup_read.active_dialogs(client, utc_naive_now() - timedelta(hours=1))
    assert [d.id for d in found] == [2] and client.listed == 2 + catchup_read.STALE_STREAK


async def test_service_chat_with_login_codes_is_never_opened():
    client = Client({777000: [_message(1, minutes=1)]})
    assert await catchup_read.active_dialogs(client, utc_naive_now() - timedelta(hours=1)) == []


async def test_hole_before_a_stored_top_is_found():
    """Связь молча пропала, потом живое сообщение пришло и сохранилось: дыра перед ним не видна по верхнему."""
    await _event("tg:5:1", minutes=9)
    await _event("tg:5:3", minutes=5)
    client = Client({5: [_message(1, minutes=9), _message(2, minutes=7), _message(3, minutes=5)]})
    stored = []
    await catchup.Catchup(client, SLOT, _saver(stored))._pass(utc_naive_now() - timedelta(hours=1), sweep=True)
    assert stored == [2]


async def test_first_start_continues_from_the_last_stored_message():
    await _event("tg:5:2", hours=2)
    floor = await catchup.starting_floor(SLOT, utc_naive_now())
    assert abs(floor - (utc_naive_now() - timedelta(hours=2) - catchup.OVERLAP)) < timedelta(seconds=5)
    # живое сообщение пришло раньше дочитки: отметка уже записана и не сдвигается за дыру
    await _event("tg:5:9", seconds=1)
    assert await catchup.starting_floor(SLOT, utc_naive_now()) - floor < timedelta(seconds=5)


async def test_new_account_does_not_pull_its_history():
    floor = await catchup.starting_floor(SimpleNamespace(id="a" * 16), utc_naive_now())
    assert utc_naive_now() - floor < catchup.OVERLAP + timedelta(seconds=5)


async def test_long_outage_is_bounded_and_reported(caplog):
    await catchup_store.save_mark("primary", utc_naive_now() - timedelta(days=30))
    floor = await catchup.starting_floor(SLOT, utc_naive_now())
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
        return 1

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


TEMPORARY = [ServerError(None, "INTERNAL", 500), TimedOutError(None, "Timeout", 503),
             ValueError("Request was unsuccessful 5 time(s)")]


@pytest.mark.parametrize("error", TEMPORARY, ids=lambda e: type(e).__name__)
async def test_temporary_refusal_holds_the_mark_until_the_chat_is_read(error, pauses):
    old = utc_naive_now() - timedelta(hours=1)
    await catchup_store.save_mark("primary", old)
    client = Client({1: [_message(1, minutes=1)]}, {1: [error] * 6})
    stored, marks = [], []

    async def watch(message):
        marks.append(await catchup_store.load_mark("primary"))
        return await _saver(stored)(message)

    job = catchup.Catchup(client, SLOT, watch)
    await job.prepare()
    await job._pass(old)
    assert (stored, marks) == ([1], [old]) and client.reads.count(1) == 7
    assert [p for p in pauses if p >= 5] == [5, 10, 20, 40, 80, 160]   # никто не ответил: ждём, не бросаем
    assert await catchup_store.load_mark("primary") > old


async def test_one_broken_chat_lags_alone_and_is_read_later():
    old = utc_naive_now() - timedelta(hours=1)
    client = Client({1: [_message(1, minutes=9)], 2: [_message(2, minutes=9)]},
                    {2: [ServerError(None, "INTERNAL", 500)] * 4})
    stored = []
    job = catchup.Catchup(client, SLOT, _saver(stored))
    await job.prepare()
    await job._pass(old)
    assert stored == [1] and client.reads.count(1) == 1              # прочитанное не перечитывается
    assert await catchup_store.load_mark("primary") > old            # отметка аккаунта ушла вперёд

    later = catchup.Catchup(client, SLOT, _saver(stored))            # перезапуск: отставший чат помнит база
    await later.prepare()
    await later._pass(old)
    assert client.reads.count(2) == 3 and later._lagging.due() == {}
    for expected in ([1, 1], [1, 1, 2]):                             # ещё сбой, затем успех
        for row in later._lagging._chats.values():
            row["next"] = old.isoformat()
        assert later._lagging.due() == {2: old}
        await later._lagging_pass()
        assert stored == expected
    assert await catchup_store.load_lagging("primary") == {}


async def test_mark_stays_when_the_lagging_chat_cannot_be_recorded(monkeypatch):
    old = utc_naive_now() - timedelta(hours=1)
    client = Client({1: [_message(1, minutes=9)], 2: [_message(2, minutes=9)]},
                    {2: [ServerError(None, "INTERNAL", 500)] * 5})
    monkeypatch.setattr(catchup_lag, "save_lagging", AsyncMock(side_effect=ConnectionError))
    stored = []
    job = catchup.Catchup(client, SLOT, _saver(stored))
    await job._pass(old)
    assert stored == [1, 2]


async def test_service_messages_are_skipped_like_in_live_updates():
    service = _message(1, minutes=2)
    service.action = object()
    stored = []
    await _read(Client({1: [service, _message(2, minutes=1)]}), stored)
    assert stored == [2]


async def test_sweep_starts_from_the_last_complete_pass(monkeypatch):
    floors = []

    async def read(_c, _s, _f, floor, *_a, **_kw):
        floors.append(floor)
        if len(floors) == 2:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(catchup, "read_missed", read)
    job = catchup.Catchup(Client({}), SLOT, AsyncMock())
    await job.prepare()
    clock = [utc_naive_now()]
    began = clock[0]
    monkeypatch.setattr(catchup, "utc_naive_now", lambda: clock[0])

    async def sleep(seconds):
        clock[0] += timedelta(seconds=seconds * 5)                   # минутные паузы растянулись впятеро
    monkeypatch.setattr(catchup.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await job.run()
    assert floors[1] == began - catchup.OVERLAP


@pytest.mark.parametrize("sweep", [False, True])
async def test_healthy_chat_without_news_proves_that_telegram_works(sweep):
    """Здоровому чату читать нечего: его верхнее сообщение уже в базе. Второй чат вечно отвечает 5xx."""
    old = utc_naive_now() - timedelta(hours=1)
    ago = {"minutes": 9} if sweep else {"days": 2}                   # в обычный проход он просто не попадает
    client = Client({1: [_message(1, **ago)], 2: [_message(2, minutes=9)]},
                    {2: [ServerError(None, "INTERNAL", 500)] * 50})
    await _event("tg:1:1")
    stored = []
    job = catchup.Catchup(client, SLOT, _saver(stored))
    await job._pass(old, sweep=sweep)
    assert client.reads.count(2) == catchup.DIALOG_ATTEMPTS and stored == []
    assert await catchup_store.load_mark("primary") > old
    assert (await catchup_store.load_lagging("primary"))["2"]["since"] == old.isoformat()


async def test_no_chat_can_be_read_so_nobody_lags():
    error = ServerError(None, "INTERNAL", 500)
    client = Client({1: [_message(1, days=2)], 2: [_message(2, minutes=9)]}, {1: [error] * 50, 2: [error] * 6})
    stored = []
    await catchup.Catchup(client, SLOT, _saver(stored))._pass(utc_naive_now() - timedelta(hours=1))
    assert stored == [2] and await catchup_store.load_lagging("primary") == {}


@pytest.mark.parametrize("error", [ChatAdminRequiredError, ChannelPublicGroupNaError, ChannelBannedError])
async def test_permanent_refusal_drops_the_chat_at_once(error):
    old = utc_naive_now() - timedelta(hours=1)
    client = Client({1: [_message(1, minutes=9)], 2: [_message(2, minutes=9)]}, {2: [error(None)] * 9})
    stored = []
    job = catchup.Catchup(client, SLOT, _saver(stored))
    await job._pass(old)
    assert stored == [1] and client.reads.count(2) == 1
    assert await catchup_store.load_lagging("primary") == {} and await catchup_store.load_mark("primary") > old


async def test_ban_on_writing_does_not_close_the_chat_for_reading():
    client = Client({1: [_message(1, minutes=9)]}, {1: [UserBannedInChannelError(None)]})
    stored = []
    await catchup.Catchup(client, SLOT, _saver(stored))._pass(utc_naive_now() - timedelta(hours=1))
    assert stored == [1]


async def test_start_ignores_live_messages_and_old_history():
    """Запрос ограничен окном. Живое сообщение, пришедшее после подключения, не сдвигает начало."""
    connected = utc_naive_now() - timedelta(minutes=5)
    await _event("tg:5:1", days=30)
    assert await catchup_store.last_saved_at("userbot", connected - catchup.MAX_AGE, connected) is None
    await _event("tg:5:2", hours=2)
    await _event("tg:5:3", minutes=1)
    floor = await catchup.starting_floor(SLOT, connected)
    assert abs(floor - (utc_naive_now() - timedelta(hours=2) - catchup.OVERLAP)) < timedelta(seconds=5)


async def test_failing_start_query_is_repeated(monkeypatch, pauses):
    real, faults = catchup.last_saved_at, [TimeoutError(), TimeoutError()]

    async def slow(*args):
        if faults:
            raise faults.pop()
        return await real(*args)

    monkeypatch.setattr(catchup, "last_saved_at", slow)
    job = catchup.Catchup(Client({}), SLOT, AsyncMock())
    began = job._read_from
    assert await job.prepare() == began - catchup.OVERLAP and pauses == [5, 10]
    assert await catchup_store.load_mark("primary") == began


async def test_mark_does_not_run_ahead_of_the_last_reading(monkeypatch):
    """Пропущенное внутри соединения ищет следующий проход, в том числе после перезапуска."""
    began, marks = utc_naive_now(), []
    clock = [began]
    monkeypatch.setattr(catchup, "utc_naive_now", lambda: clock[0])
    monkeypatch.setattr(catchup, "read_missed", AsyncMock(return_value=0))

    async def sleep(seconds):
        marks.append(await catchup_store.load_mark("primary"))
        clock[0] += timedelta(seconds=seconds)
        if len(marks) == 20:
            raise asyncio.CancelledError
    monkeypatch.setattr(catchup.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await catchup.Catchup(Client({}), SLOT, AsyncMock()).run()
    assert set(marks) == {began}


async def test_mark_held_back_after_the_pass_is_saved_later(monkeypatch):
    old, held, slept = utc_naive_now() - timedelta(hours=1), [True], []
    await catchup_store.save_mark("primary", old)

    async def sleep(_seconds):
        slept.append(await catchup_store.load_mark("primary"))
        held[0] = False
        if len(slept) == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(catchup.asyncio, "sleep", sleep)
    job = catchup.Catchup(Client({}), SLOT, AsyncMock(), hold=lambda: held[0])
    with pytest.raises(asyncio.CancelledError):
        await job.run()
    assert slept == [old, job._read_from]


async def test_history_older_than_the_floor_is_not_stored():
    class Generous(Client):
        async def iter_messages(self, chat, *, offset_date=None, **kw):   # граница не соблюдена
            async for message in super().iter_messages(chat, **kw):
                yield message

    stored = []
    await _read(Generous({5: [_message(1, days=90), _message(2, minutes=5)]}), stored)
    assert stored == [2]
