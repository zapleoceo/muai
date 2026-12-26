"""room_inbox_wait: отвечает сразу при непрочитанном, будится room_post, без дублей по after_id."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.event import listen
from vera_mcp import room_inbox_wait as w
from vera_mcp import room_tools as r
from vera_mcp import room_wake
from vera_shared.db.engine import get_engine

pytestmark = pytest.mark.asyncio


def _ctx(client: str) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": client})))


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setattr(r.room_push, "schedule_push", lambda _m: None)


async def test_returns_at_once_when_unread_exists(sqlite_db) -> None:
    await r.room_post("ping", _ctx("dot"), to="claude", message_id="m1")
    started = time.monotonic()
    res = await w.room_inbox_wait(_ctx("claude"), timeout_s=5)
    assert [m["body"] for m in res["messages"]] == ["ping"]
    assert res["timed_out"] is False
    assert time.monotonic() - started < 2


async def test_times_out_without_messages(sqlite_db) -> None:
    res = await w.room_inbox_wait(_ctx("claude"), timeout_s=1)
    assert res["messages"] == [] and res["timed_out"] is True


async def test_wakes_on_post_during_wait(sqlite_db) -> None:
    waiter = asyncio.create_task(w.room_inbox_wait(_ctx("claude"), timeout_s=20))
    await asyncio.sleep(0.2)
    started = time.monotonic()
    await r.room_post("hello", _ctx("dot"), to="claude", message_id="m2")
    res = await asyncio.wait_for(waiter, 5)
    assert [m["body"] for m in res["messages"]] == ["hello"]
    assert time.monotonic() - started < 2


async def test_own_message_does_not_wake(sqlite_db, monkeypatch) -> None:
    monkeypatch.setattr(w, "RECHECK_S", 0.2)
    waiter = asyncio.create_task(w.room_inbox_wait(_ctx("claude"), timeout_s=1))
    await asyncio.sleep(0.1)
    await r.room_post("self", _ctx("claude"), to="dot", message_id="own")
    res = await waiter
    assert res["timed_out"] is True


async def test_after_id_skips_already_seen(sqlite_db) -> None:
    first = await r.room_post("one", _ctx("dot"), to="claude", message_id="a1")
    seen = first["message"]["id"]
    timed = await w.room_inbox_wait(_ctx("claude"), timeout_s=1, after_id=seen)
    assert timed["timed_out"] is True
    await r.room_post("two", _ctx("dot"), to="claude", message_id="a2")
    res = await w.room_inbox_wait(_ctx("claude"), timeout_s=1, after_id=seen)
    assert [m["body"] for m in res["messages"]] == ["two"]


async def test_recheck_catches_message_without_signal(sqlite_db, monkeypatch) -> None:
    monkeypatch.setattr(w, "RECHECK_S", 0.2)

    async def silent_bump(*_args, **_kw) -> None:
        return None

    monkeypatch.setattr(r.room_wake, "bump", silent_bump)
    waiter = asyncio.create_task(w.room_inbox_wait(_ctx("claude"), timeout_s=5))
    await asyncio.sleep(0.1)
    await r.room_post("quiet", _ctx("dot"), to="claude", message_id="q1")
    res = await asyncio.wait_for(waiter, 3)
    assert [m["body"] for m in res["messages"]] == ["quiet"]


async def test_a_signal_before_the_wait_is_not_lost(sqlite_db) -> None:
    with room_wake.waiting("main", "claude", None) as waiter:
        assert await room_wake.wait_since(waiter, 0.05) is False
        await room_wake.bump("claude", room="main")
        assert await room_wake.wait_since(waiter, 5) is True
        assert waiter.take() is False and await room_wake.wait_since(waiter, 0.05) is False
        await room_wake.bump()
        assert await room_wake.wait_since(waiter, 5) is True and waiter.take() is True


@pytest.mark.parametrize(("to", "room", "woken"), [
    ("claude", "main", ["claude"]), (None, "main", ["claude", "codex"]),
    ("Acer_Vera", "main", ["claude", "codex"]),   # метка сессии: чья она, решает запрос
    ("claude", "other", ["elsewhere"])])
async def test_only_the_addressee_is_woken(monkeypatch, to, room, woken) -> None:
    monkeypatch.setattr(room_wake, "configured_agents", lambda: {"claude", "codex"})
    with (room_wake.waiting("main", "claude", None) as one, room_wake.waiting("main", "codex", None) as two,
          room_wake.waiting("other", "claude", None) as three):
        room_wake._on_message(None, 0, "", json.dumps({"room": room, "to": to}))
        names = {"claude": one, "codex": two, "elsewhere": three}
        assert [n for n, w in names.items() if w.event.is_set()] == woken


async def test_a_signal_of_the_previous_version_wakes_the_room(monkeypatch) -> None:
    with room_wake.waiting("main", "claude", None) as one, room_wake.waiting("other", "claude", None) as two:
        room_wake._on_message(None, 0, "", "main")
        assert one.event.is_set() and not two.event.is_set()


async def test_a_broken_connection_makes_everybody_read_again() -> None:
    with room_wake.waiting("main", "claude", None) as waiter:
        room_wake._on_close(None)
        assert waiter.event.is_set() and waiter.take() is True


class _Counts:
    """Сколько раз собран полный ответ и сколько запросов сделал каждый ожидающий."""

    def __init__(self, monkeypatch) -> None:
        self.full: list[str] = []
        self.light: list[str] = []
        real_full, real_light = w.room_inbox, w.messages.first_unread

        async def full(ctx, **kw):
            self.full.append(w.client_of(ctx))
            return await real_full(ctx, **kw)

        async def light(**kw):
            self.light.append(kw["agent"])
            return await real_light(**kw)

        monkeypatch.setattr(w, "room_inbox", full)
        monkeypatch.setattr(w.messages, "first_unread", light)

    async def settled(self, checks: int) -> None:
        async with asyncio.timeout(30):
            while len(self.light) < checks:
                await asyncio.sleep(0.01)


async def test_a_message_for_another_agent_costs_nothing(sqlite_db, monkeypatch) -> None:
    monkeypatch.setattr(room_wake, "configured_agents", lambda: {"claude", "codex", "dot"})
    counts = _Counts(monkeypatch)
    waiter = asyncio.create_task(w.room_inbox_wait(_ctx("claude"), timeout_s=80))
    await counts.settled(1)
    for n in range(5):
        await r.room_post("not for you", _ctx("dot"), to="codex", message_id=f"x{n}")
    await asyncio.sleep(0.3)
    assert (counts.light, counts.full) == (["claude"], [])
    await r.room_post("for you", _ctx("dot"), to="claude", message_id="y")
    res = await asyncio.wait_for(waiter, 30)
    assert [m["body"] for m in res["messages"]] == ["for you"]
    assert (counts.light, counts.full) == (["claude"] * 2, ["claude"])


async def test_a_wake_without_news_is_one_query(sqlite_db, monkeypatch) -> None:
    """Общее сообщение от самого ожидающего будит его, но полный ответ не собирается."""
    counts, queries = _Counts(monkeypatch), []
    waiter = asyncio.create_task(w.room_inbox_wait(_ctx("claude"), timeout_s=80))
    await counts.settled(1)
    await asyncio.sleep(0.3)
    engine = get_engine().sync_engine
    listen(engine, "before_cursor_execute", lambda *a: queries.append(a[2]))
    await room_wake.bump(room="main")
    await counts.settled(2)
    await asyncio.sleep(0.3)
    waiter.cancel()
    assert len(queries) == 1 and "room_messages" in queries[0] and counts.full == []


async def test_among_many_waiters_only_the_addressee_reads(sqlite_db, monkeypatch) -> None:
    names = [f"agent-{n}" for n in range(20)]
    monkeypatch.setattr(room_wake, "configured_agents", lambda: {*names, "dot"})
    counts = _Counts(monkeypatch)
    waiters = {name: asyncio.create_task(w.room_inbox_wait(_ctx(name), timeout_s=80)) for name in names}
    await counts.settled(20)
    await r.room_post("you", _ctx("dot"), to="agent-7", message_id="one")
    assert (await asyncio.wait_for(waiters.pop("agent-7"), 30))["messages"]
    assert counts.light[20:] == ["agent-7"] and counts.full == ["agent-7"]
    await r.room_post("all", _ctx("dot"), message_id="two")
    for res in await asyncio.wait_for(asyncio.gather(*waiters.values()), 60):
        assert [m["body"] for m in res["messages"]] == ["all"]
    assert sorted(counts.full) == sorted(names)
    assert not room_wake._waiters


async def test_a_held_message_is_checked_soon(sqlite_db, monkeypatch) -> None:
    """Откат чужой транзакции сигнала не шлёт, поэтому ждать RECHECK_S нельзя."""
    await r.room_post("held", _ctx("dot"), to="claude", message_id="h1")
    counts, checks = _Counts(monkeypatch), []

    async def held(_room: str, message_id: int) -> bool:
        checks.append(message_id)
        assert counts.full == []
        return len(checks) < 3

    monkeypatch.setattr(w.messages, "held_back", held)
    monkeypatch.setattr(w, "RECHECK_S", 60)
    monkeypatch.setattr(w, "HELD_RECHECK_S", 0.05)
    res = await asyncio.wait_for(w.room_inbox_wait(_ctx("claude"), timeout_s=80), 30)
    assert [m["body"] for m in res["messages"]] == ["held"] and len(checks) == 3


async def test_a_failed_reading_of_cards_is_logged_and_repeated(monkeypatch, caplog) -> None:
    calls = []

    async def broken(_room: str):
        calls.append(1)
        raise RuntimeError("secret text")

    monkeypatch.setattr(room_wake, "free_cards", broken)
    room_wake._bind_loop()
    for n in (1, 2):
        room_wake._on_live(None, 0, "", "tasks")
        task = room_wake._scan
        assert task is not None   # ссылка есть, сборщик мусора задачу не заберёт
        await asyncio.wait([task])
        await asyncio.sleep(0)
        assert len(calls) == n
    assert "RuntimeError" in caplog.text and "secret text" not in caplog.text
    room_wake._on_live(None, 0, "", "inbox")
    assert room_wake._scan is task
