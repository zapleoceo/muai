"""Доска пульта одним заходом: без кэша, общий полёт одновременных запросов, число SQL."""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard import tasks_board, tasks_service
from dashboard.console.queue_view import queue_view
from sqlalchemy import event
from vera_shared.db.engine import get_engine, get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@contextmanager
def statements() -> Iterator[list[str]]:
    seen: list[str] = []
    engine = get_engine().sync_engine

    def record(conn, cursor, sql, *args) -> None:
        seen.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def held(task_id: str) -> int:
    claim = await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900, title=task_id)
    return claim["fencing_token"]


async def test_direct_field_change_without_event_is_seen_by_the_next_read(sqlite_db):
    await tasks.open_task(room="main", task_id="T-1", agent="dot", title="без держателя", paths=[])
    first = await queue_view("active")
    assert next(i for i in first.items if i.task_id == "T-1").state == "unassigned"
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "T-1"))
        row.status, row.lease_holder = "in_progress", "dot"
        row.lease_until = utc_naive_now() + timedelta(minutes=5)
        await s.commit()
    item = next(i for i in (await queue_view("active")).items if i.task_id == "T-1")
    assert item.state == "in_progress" and item.holder is not None


async def test_heartbeat_renewal_is_read_fresh(sqlite_db):
    token = await held("T-1")
    before = (await tasks_board.load_board_shared()).tabs
    await tasks.update(room="main", task_id="T-1", agent="claude", fencing_token=token, extend_seconds=3600)
    after = (await tasks_board.load_board_shared()).tabs
    old = next(i for i in before["work"] if i.row.task_id == "T-1").row.lease_until
    new = next(i for i in after["work"] if i.row.task_id == "T-1").row.lease_until
    assert new > old


@pytest.fixture
def slow_board(monkeypatch):
    calls: list[object] = []
    real = tasks_board.load_board

    async def slow(now):
        calls.append(now)
        await asyncio.sleep(0.05)
        return await real(now)

    monkeypatch.setattr(tasks_board, "load_board", slow)
    return calls


async def test_concurrent_reads_share_one_flight_and_sequential_reads_do_not(sqlite_db, slow_board):
    await held("T-1")
    now = utc_naive_now()
    boards = await asyncio.gather(*(tasks_board.load_board_shared(now) for _ in range(8)))
    assert len(slow_board) == 1
    boards[0].tabs["work"].clear()
    assert boards[1].tabs["work"]
    await tasks_board.load_board_shared(now)
    assert len(slow_board) == 2


async def test_concurrent_reads_with_heartbeats_still_read_once(sqlite_db, slow_board):
    token = await held("T-1")
    now = utc_naive_now()

    async def beats() -> None:
        for _ in range(3):
            await tasks.update(room="main", task_id="T-1", agent="claude", fencing_token=token,
                               extend_seconds=900)

    await asyncio.gather(beats(), *(tasks_board.load_board_shared(now) for _ in range(6)))
    assert len(slow_board) == 1


async def test_reads_for_a_distant_now_do_not_join(sqlite_db, slow_board):
    now = utc_naive_now()
    await asyncio.gather(tasks_board.load_board_shared(now),
                         tasks_board.load_board_shared(now + timedelta(hours=1)))
    assert len(slow_board) == 2


async def test_a_cancelled_reader_does_not_cancel_the_shared_read(sqlite_db, slow_board):
    now = utc_naive_now()
    first = asyncio.ensure_future(tasks_board.load_board_shared(now))
    second = asyncio.ensure_future(tasks_board.load_board_shared(now))
    await asyncio.sleep(0.01)
    first.cancel()
    assert (await second).tabs == {"work": [], "me": [], "done": []}
    assert len(slow_board) == 1


async def test_a_failed_read_is_not_reused(sqlite_db, monkeypatch):
    calls: list[object] = []
    real = tasks_board.load_board

    async def flaky(now):
        calls.append(now)
        if len(calls) == 1:
            raise RuntimeError("сбой чтения")
        return await real(now)

    monkeypatch.setattr(tasks_board, "load_board", flaky)
    with pytest.raises(RuntimeError):
        await tasks_board.load_board_shared()
    assert (await tasks_board.load_board_shared()).recent_done == []
    assert len(calls) == 2


async def test_board_matches_the_separate_reads(sqlite_db):
    for n in range(6):
        token = await held(f"T-{n}")
        if n % 3 == 0:
            await questions.ask(room="main", task_id=f"T-{n}", agent="claude", fencing_token=token,
                                question="вопрос?")
        elif n % 3 == 1:
            await tasks.release(room="main", task_id=f"T-{n}", agent="claude", fencing_token=token,
                                status="done")
    now = utc_naive_now()
    board = await tasks_board.load_board(now)
    tabs = await tasks_service.load_tabs(now)
    pick = lambda t: {k: [(i.row.task_id, i.attention) for i in v] for k, v in t.items()}  # noqa: E731
    assert pick(board.tabs) == pick(tabs)
    assert sorted(i.row.task_id for i in board.recent_done) == ["T-1", "T-4"]


async def test_queue_reads_three_statements_besides_the_session_and_notes(sqlite_db):
    for n in range(5):
        token = await held(f"T-{n}")
        if n == 0:
            await questions.ask(room="main", task_id="T-0", agent="claude", fencing_token=token,
                                question="вопрос?")
    async with client(console_app()) as c:
        with statements() as seen:
            response = await c.get("/console/api/queue?tab=active")
    assert response.status_code == 200
    tasks_sql = [q for q in seen if "room_task" in q]
    # строки доски, входы внимания одним UNION; сессия и заметки сторожа — отдельно
    assert len(tasks_sql) == 2, tasks_sql
    assert len(seen) == 4
