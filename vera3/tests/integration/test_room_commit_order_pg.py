"""Лента комнаты при параллельных транзакциях: запись не ждёт чужих, чтение по курсору ничего не теряет."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]

NO_WAIT_S = 5


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    from vera_shared.db.engine import close_engine, get_session, init_engine

    await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


class _Undo(Exception):
    pass


async def _post(message_id: str, **values: str) -> int:
    from vera_shared.room.messages import post_message

    msg, _ = await asyncio.wait_for(post_message(
        **{"room": "main", "message_id": message_id, "from_agent": "dot", "body": message_id, **values}),
        NO_WAIT_S)
    return msg["id"]


async def _add(s, message_id: str, **values: str) -> int:
    from vera_shared.room.messages import add_message

    row = await add_message(s, **{"room": "main", "message_id": message_id, "from_agent": "dot",
                                  "body": message_id, **values})
    return row.id


@asynccontextmanager
async def _open(get_session, *, undo: bool = False):
    """Транзакция, которая остаётся открытой до конца блока и потом фиксируется или откатывается."""
    try:
        async with get_session() as s:
            yield s
            if undo:
                raise _Undo
    except _Undo:
        pass


async def _seen(after: int = 0) -> list[str]:
    """Что отдают вход и история; они обязаны совпадать."""
    from vera_shared.room.messages import history, inbox

    items, _ = await inbox(agent="claude", room="main", consumer="c", limit=50, after_id=after)
    assert [m["id"] for m in await history(room="main", limit=50, after_id=after)] == [m["id"] for m in items]
    assert [m["id"] for m in await history(room="main", limit=50) if m["id"] > after] == [m["id"] for m in items]
    return [m["body"] for m in items]


async def _ack(up_to: int) -> int:
    from vera_shared.room.messages import ack

    return await ack(agent="claude", room="main", consumer="c", up_to_id=up_to)


@pytest.mark.parametrize(("undo", "after_end"), [(False, ["first", "second"]), (True, ["second"])])
async def test_a_post_does_not_wait_and_the_reader_loses_nothing(pg_db, undo, after_end):
    from vera_shared.room.messages import held_back

    old = await _post("old")
    async with _open(pg_db, undo=undo) as s:
        first = await _add(s, "first")
        second = await _post("second")
        assert first < second
        assert await _seen() == ["old"], "старое читается, новое ждёт номера first"
        assert await _ack(second) == old
        assert await held_back("main") is True
    assert await _seen(after=old) == after_end
    assert await held_back("main") is False
    assert await _ack(second) == second


async def test_a_transaction_that_only_started_earlier_holds_nothing(pg_db):
    async with _open(pg_db) as s:
        await s.execute(text("SELECT txid_current()"))
        await _post("second")
        assert await _seen() == ["second"]
        await _add(s, "late")
        assert await _seen() == ["second"]
    assert await _seen() == ["second", "late"]


async def test_a_writer_without_a_mark_closes_the_feed(pg_db):
    await _post("old")
    async with _open(pg_db) as s:
        await s.execute(text("INSERT INTO room_messages (room, message_id, from_agent, status, body) "
                             "VALUES ('main', 'raw', 'dot', 'info', 'raw')"))
        await _post("second")
        assert await _seen() == []
        assert await _ack(10**6) == 0
    assert await _seen() == ["old", "raw", "second"]


async def test_the_newest_reply_does_not_overtake_an_open_one(pg_db):
    from vera_shared.room.messages import latest_reply

    reply = {"status": "ack", "in_reply_to": "q"}

    async def newest():
        return await latest_reply(room="main", asked={"q": "dot", "q2": "claude"}, status="ack")

    async with _open(pg_db) as s:
        await _add(s, "first", **reply)
        second = await _post("second", from_agent="claude", status="ack", in_reply_to="q2")
        assert await newest() is None
    assert await newest() == (second, "claude")


async def test_a_concurrent_repeat_stays_one_message(pg_db):
    from vera_shared.room.messages import post_message

    async with _open(pg_db) as s:
        await _add(s, "same")
        repeat = asyncio.create_task(post_message(
            room="main", message_id="same", from_agent="dot", body="same"))
        await asyncio.sleep(0.5)
        assert not repeat.done(), "повтор ждёт исхода первой записи с тем же message_id"
    _, deduped = await asyncio.wait_for(repeat, NO_WAIT_S)
    assert deduped is True
    assert await _seen() == ["same"]


@pytest.mark.parametrize("undo", [False, True])
async def test_a_waiter_gets_the_held_message_when_the_open_transaction_ends(pg_db, monkeypatch, undo):
    from vera_mcp import room_inbox_wait as w

    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude"})))
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setattr(w, "RECHECK_S", 60)
    # коммит будит сигналом, откат сигнала не шлёт
    monkeypatch.setattr(w, "HELD_RECHECK_S", 0.3 if undo else 60)
    async with _open(pg_db, undo=undo) as s:
        await _add(s, "first")
        waiter = asyncio.create_task(w.room_inbox_wait(ctx, timeout_s=30))
        await asyncio.sleep(1)
        await _post("second")
        await asyncio.sleep(1)
        assert not waiter.done()
    result = await asyncio.wait_for(waiter, 10)
    assert [m["body"] for m in result["messages"]] == (["second"] if undo else ["first", "second"])


def _ctx(client: str) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": client})))


async def test_a_real_signal_wakes_only_the_addressee(pg_db, monkeypatch):
    """Сообщение пишет другая служба: свой bump() не зовётся, будит только LISTEN."""
    from vera_mcp import room_inbox_wait as w
    from vera_mcp import room_wake

    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setattr(w, "RECHECK_S", 60)
    monkeypatch.setattr(room_wake, "configured_agents", lambda: {"claude", "codex", "dot"})
    reads: list[str] = []
    initial_reads_done = asyncio.Event()
    real = w.messages.first_unread

    async def counted(**kw):
        unread = await real(**kw)
        reads.append(kw["agent"])
        if set(reads) == {"claude", "codex"}:
            initial_reads_done.set()
        return unread

    monkeypatch.setattr(w.messages, "first_unread", counted)
    mine, other = (asyncio.create_task(w.room_inbox_wait(_ctx(name), timeout_s=60)) for name in ("claude", "codex"))
    try:
        await asyncio.wait_for(initial_reads_done.wait(), 20)
        from vera_shared.room.messages import post_message

        await post_message(room="main", message_id="m", from_agent="dot", body="hello", to_agent="claude")
        result = await asyncio.wait_for(mine, 10)
        assert [m["body"] for m in result["messages"]] == ["hello"]
        assert sorted(reads) == ["claude", "claude", "codex"] and not other.done()
    finally:
        mine.cancel()
        other.cancel()
        await asyncio.gather(mine, other, return_exceptions=True)


async def test_the_journal_trigger_reports_a_new_free_card(pg_db, monkeypatch):
    from vera_mcp import room_wake
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.task_events import record_event

    sql = (Path(__file__).resolve().parents[2] / "infra/migrations/100_console_prefs.sql").read_text("utf-8")
    function = re.search(r"CREATE OR REPLACE FUNCTION console_live_notify.*?END \$\$;", sql, re.S)
    trigger = re.search(r"CREATE OR REPLACE TRIGGER console_live_tasks.*?;", sql, re.S)
    assert function and trigger
    monkeypatch.setenv("OFFICE_ROOM", "main")
    async with pg_db() as s:
        await s.execute(text(function[0]))
        await s.execute(text(trigger[0]))
    with room_wake.waiting("main", "claude", "Acer") as waiter:
        await room_wake.ensure_listener()
        async with asyncio.timeout(20):
            while room_wake._free is None:
                await asyncio.sleep(0.05)
        async with pg_db() as s:
            s.add(RoomTaskRow(room="main", task_id="fresh", created_by="dot", auto_pickup=True))
            await s.flush()
            await record_event(s, room="main", task_id="fresh", kind="created", agent="dot")
        assert await room_wake.wait_since(waiter, 10) and room_wake.version("Acer")


async def test_dependency_done_signal_is_transactional_and_only_fires_on_transition(pg_db):
    import asyncpg
    from dashboard.dependency_ready import CHANNEL
    from knowledge_pg_kit import DSN, run_sql
    from vera_shared.db.models_room import RoomTaskRow

    child = {"room": "project-room", "task_id": "child-17"}
    update_status = text("UPDATE room_tasks SET status = :status WHERE room = :room AND task_id = :task_id")
    heard: asyncio.Queue[str] = asyncio.Queue()
    listener = await asyncpg.connect(DSN)

    async def no_task_notification() -> None:
        # A notification barrier on the same channel rules out already committed messages
        # without a race-prone sleep. The callback queues messages in received order.
        await listener.execute("SELECT pg_notify($1, 'test-barrier')", CHANNEL)
        assert await asyncio.wait_for(heard.get(), NO_WAIT_S) == "test-barrier"

    try:
        await run_sql(listener, "156_office_dependency_done.sql")
        await listener.add_listener(CHANNEL, lambda *args: heard.put_nowait(args[-1]))
        async with pg_db() as s:
            s.add(RoomTaskRow(**child, created_by="codex"))
            await s.flush()
            await s.execute(update_status, child | {"status": "in_progress"})
        await no_task_notification()

        async with _open(pg_db, undo=True) as s:
            await s.execute(update_status, child | {"status": "done"})
            await no_task_notification()
        await no_task_notification()

        async with pg_db() as s:
            await s.execute(update_status, child | {"status": "done"})
            await no_task_notification()
        assert json.loads(await asyncio.wait_for(heard.get(), NO_WAIT_S)) == ["project-room", "child-17"]
        await no_task_notification()

        async with pg_db() as s:
            await s.execute(update_status, child | {"status": "done"})
            await s.execute(text("UPDATE room_tasks SET title = 'renamed' WHERE room = :room AND task_id = :task_id"),
                            child)
        await no_task_notification()
    finally:
        await listener.close()
