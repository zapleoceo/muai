"""Общий тикер потоков пульта: один опрос базы на процесс, вход и курсор — у каждого потока свои."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import pytest
from console_kit import console_token
from dashboard.console import live, live_hub, live_ticker, live_topics, session
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from vera_shared.db.engine import get_engine
from vera_shared.room import tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
SESSION_TABLE = "console_revoked_sessions"
# журнал 1 + inbox 1 + inbox_feed 2 + prefs 1 + hub 2; раз в TAIL_EVERY тиков ещё 2 на хвост
PER_TICK, TAIL_QUERIES = 7, 2
FIVE_TICKS = PER_TICK * live.TAIL_EVERY + TAIL_QUERIES


async def never() -> bool:
    return False


async def always() -> bool:
    return True


def session_check(cookie: str) -> Callable[[], Awaitable[bool]]:
    async def allowed() -> bool:
        return await session.active_session(cookie) is not None
    return allowed


async def frame(stream: AsyncIterator[str]) -> str | None:
    """Следующий кадр или None, если поток закрылся; зависание — падение теста."""
    async def step() -> str | None:
        async for raw in stream:
            return raw
        return None

    return await asyncio.wait_for(step(), 5)


def parse(raw: str | None) -> tuple[str, int, dict]:
    assert raw is not None
    lines = dict(line.split(": ", 1) for line in raw.strip().splitlines())
    return lines["event"], int(lines["id"]), json.loads(lines["data"])


async def claim(task_id: str) -> None:
    await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900, title="задача")


@asynccontextmanager
async def opened(count: int, *, after: int | None = None, allowed: Callable | None = None,
                 **timing: float) -> AsyncIterator[list]:
    streams = [live.change_stream(after, never, allowed or always, **{"poll_s": 0, **timing})
               for _ in range(count)]
    try:
        yield streams
    finally:
        for stream in streams:
            await stream.aclose()


@asynccontextmanager
async def counted() -> AsyncIterator[list[str]]:
    seen: list[str] = []

    def note(_conn, _cursor, statement, *_rest) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            seen.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


async def old_loop_queries(count: int) -> int:
    """Тело прежнего цикла: каждый поток сам читал журнал, хвост и все пробы."""
    cursors = [await live._first(None) for _ in range(count)]
    for cursor in cursors:
        await live._late_commit(cursor)
    async with counted() as seen:
        for tick in range(2, 2 + live.TAIL_EVERY):
            for cursor in cursors:
                await live._tick(cursor)
                if tick % live.TAIL_EVERY == 1:
                    await live._late_commit(cursor)
                await live_topics.probe_all()
    return len(seen)


async def shared_ticker_queries(count: int) -> tuple[int, int]:
    """Пять тиков после первого: (общие запросы, проверки сессии)."""
    async with opened(count, allowed=session_check(console_token()), heartbeat_s=0) as streams:
        for stream in streams:
            await frame(stream)
        await asyncio.gather(*(frame(s) for s in streams))
        async with counted() as seen:
            for _ in range(live.TAIL_EVERY):
                assert await asyncio.gather(*(frame(s) for s in streams)) == [": ping\n\n"] * count
    checks = sum(SESSION_TABLE in q for q in seen)
    return len(seen) - checks, checks


@pytest.mark.parametrize("count", [1, 3])
async def test_queries_do_not_grow_with_streams_except_the_session_check(count):
    await claim("T-1")
    assert await old_loop_queries(count) == FIVE_TICKS * count
    assert await shared_ticker_queries(count) == (FIVE_TICKS, live.TAIL_EVERY * count)


async def test_a_revoked_session_closes_only_its_own_stream():
    mine, other = console_token(), console_token()
    async with (opened(1, allowed=session_check(mine)) as [revoked],
                opened(1, allowed=session_check(other)) as [kept]):
        await frame(revoked)
        await frame(kept)
        await session.revoke(mine)
        await claim("T-1")
        closed, change = await asyncio.gather(frame(revoked), frame(kept))
        assert closed is None and parse(change)[0] == "change"
        await claim("T-2")
        assert parse(await frame(kept))[0] == "change"


async def test_a_slow_client_delays_nobody_and_catches_up_with_the_latest():
    async with opened(2) as [slow, fast]:
        await frame(slow)
        await frame(fast)
        for n in range(3):
            await claim(f"T-{n}")
            kind, at, _ = parse(await frame(fast))
            assert kind == "change"
        assert parse(await frame(slow)) == ("change", at, {"topic": "tasks", "cursor": at})


async def test_the_ticker_lives_only_while_streams_are_open():
    assert live_ticker._ticker is None
    async with opened(2) as [first, second]:
        await frame(first)
        ticker = live_ticker._ticker
        await frame(second)
        assert ticker is not None and live_ticker._ticker is ticker and ticker.users == 2
        async with counted() as seen:
            await asyncio.sleep(0.05)
        assert seen == [], "никто не ждёт снимка — база не опрашивается"
        await first.aclose()
        assert live_ticker._ticker is ticker and not ticker.task.done()
    assert live_ticker._ticker is None and live._open_streams == 0
    done, _ = await asyncio.wait({ticker.task}, timeout=5)
    assert done == {ticker.task}


async def test_notify_wakes_every_waiting_stream():
    async with opened(3, poll_s=30) as streams:
        for stream in streams:
            await frame(stream)
        waiting = [asyncio.create_task(frame(s)) for s in streams]
        await asyncio.sleep(0.05)
        await live_hub.bump("prefs")
        for raw in await asyncio.gather(*waiting):
            assert parse(raw)[2]["topic"] == "prefs"


async def test_reconnect_below_the_shared_window_gets_what_it_missed(monkeypatch):
    monkeypatch.setattr(live, "LOOKBACK", 1)
    await claim("T-1")
    async with opened(1) as [steady]:
        missed_from = parse(await frame(steady))[1]
        for n in range(2, 6):
            await claim(f"T-{n}")
            top = parse(await frame(steady))[1]
        async with opened(1, after=missed_from) as [back]:
            assert parse(await frame(back))[1] == missed_from
            assert parse(await frame(back)) == ("change", top, {"topic": "tasks", "cursor": top})


async def test_a_burst_over_the_limit_resyncs_every_stream(monkeypatch):
    monkeypatch.setattr(live, "LOOKBACK", 1)
    monkeypatch.setattr(live, "RESYNC_AFTER", 2)
    await claim("T-0")
    async with opened(2) as streams:
        for stream in streams:
            await frame(stream)
        for n in range(1, 7):
            await claim(f"T-{n}")
        resyncs = [parse(raw) for raw in await asyncio.gather(*(frame(s) for s in streams))]
        assert [r[0] for r in resyncs] == ["resync", "resync"]
        await claim("T-last")
        for raw in await asyncio.gather(*(frame(s) for s in streams)):
            kind, at, _ = parse(raw)
            assert kind == "change" and at > resyncs[0][1]


async def test_a_database_error_closes_all_streams_and_the_next_one_starts_afresh(monkeypatch):
    async def down() -> dict[str, str]:
        raise OperationalError("SELECT 1", {}, Exception("db down"))

    async with opened(2) as streams:
        for stream in streams:
            await frame(stream)
        with monkeypatch.context() as patch:
            patch.setattr(live_topics, "probe_all", down)
            assert await asyncio.gather(*(frame(s) for s in streams)) == [None, None]
    assert live._open_streams == 0 and live_ticker._ticker is None
    async with opened(1, heartbeat_s=0) as [fresh]:
        await frame(fresh)
        assert await frame(fresh) == ": ping\n\n"


async def test_a_stopped_ticker_never_leaves_a_stream_waiting():
    async with opened(1, poll_s=30) as [stream]:
        await frame(stream)
        waiting = asyncio.create_task(frame(stream))
        await asyncio.sleep(0.05)
        live_ticker._ticker.task.cancel()
        with pytest.raises(RuntimeError, match="live ticker stopped"):
            await waiting


async def test_a_database_blink_in_the_session_check_keeps_the_stream_open():
    async def allowed() -> bool:
        raise OperationalError("SELECT 1", {}, Exception("db down"))

    async with opened(1, allowed=allowed) as [stream]:
        await frame(stream)
        await claim("T-1")
        assert parse(await frame(stream))[0] == "change"
