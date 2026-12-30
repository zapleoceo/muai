"""Polls of the desktop that overlap compute the board once; a reader behind a new event computes anew."""
from __future__ import annotations

import asyncio

import pytest
from console_kit import seed_tasks
from dashboard import shared_read, tasks_service
from dashboard.console.attention_summary import attention_summary
from dashboard.console.owner_questions import owner_questions
from dashboard.poll_read import PollRead
from dashboard.shared_read import SharedRead
from vera_shared.room import questions
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


class Slow:
    """A read that counts its starts and ends when the test lets it."""

    def __init__(self) -> None:
        self.started = 0
        self.free = asyncio.Event()

    async def __call__(self) -> int:
        self.started += 1
        number = self.started
        await self.free.wait()
        return number

    async def running(self, count: int) -> None:
        while self.started < count:
            await asyncio.sleep(0)


async def test_readers_of_one_revision_share_the_running_read_and_nothing_is_kept() -> None:
    shared, read = SharedRead[int](), Slow()
    first = asyncio.ensure_future(shared.get(7, read))
    await read.running(1)
    second = asyncio.ensure_future(shared.get(7, read))
    newer = asyncio.ensure_future(shared.get(8, read))
    await read.running(2)
    read.free.set()
    assert await asyncio.gather(first, second, newer) == [1, 1, 2]
    assert await shared.get(8, read) == 3


async def test_a_reader_that_left_does_not_stop_the_read_and_an_error_is_not_kept() -> None:
    shared, read = SharedRead[int](), Slow()
    gone = asyncio.ensure_future(shared.get(1, read))
    await read.running(1)
    stays = asyncio.ensure_future(shared.get(1, read))
    await asyncio.sleep(0)
    gone.cancel()
    read.free.set()
    assert await stays == 1

    async def broken() -> int:
        raise RuntimeError("no database")

    with pytest.raises(RuntimeError):
        await shared.get(1, broken)
    assert await shared.get(1, read) == 2


async def test_summary_and_questions_of_one_event_build_the_board_once(sqlite_db, monkeypatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(shared_read, "monotonic", lambda: clock[0])
    qid = await seed_tasks()
    build, free, started = tasks_service._board_items, asyncio.Event(), []

    async def held(db, now, predicate=True):
        started.append(now)
        await free.wait()
        return await build(db, now, predicate)

    monkeypatch.setattr(tasks_service, "_board_items", held)
    polls = [asyncio.ensure_future(read()) for read in (attention_summary, owner_questions, owner_questions)]
    while not started:
        await asyncio.sleep(0)
    for _ in range(50):  # the other polls reach the running read
        await asyncio.sleep(0)
    free.set()
    summary, asked, again = await asyncio.gather(*polls)
    assert len(started) == 1
    assert summary.sections["tasks"].questions == 1
    assert [q.question for q in asked.items] == [q.question for q in again.items] == ["Какой домен?"]
    await owner_questions()
    assert len(started) == 1
    # The answer is a new journal event: the next poll does not wait for or reuse an older read.
    free.clear()
    clock[0] = 3.0
    stale = asyncio.ensure_future(owner_questions())
    while len(started) < 2:
        await asyncio.sleep(0)
    await questions.answer(room="main", task_id="T-held", qid=qid, text="vera.example")
    fresh = asyncio.ensure_future(owner_questions(utc_naive_now()))
    while len(started) < 3:
        await asyncio.sleep(0)
    free.set()
    assert (await fresh).items == []
    await stale


async def test_completed_read_expires_and_new_revision_bypasses_cache(monkeypatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(shared_read, "monotonic", lambda: clock[0])
    shared, read = SharedRead[int](ttl=2.5), Slow()
    read.free.set()
    assert await shared.get(7, read) == 1
    clock[0] = 2.4
    assert await shared.get(7, read) == 1
    assert await shared.get(8, read) == 2
    clock[0] = 5.0
    assert await shared.get(8, read) == 3


@pytest.mark.parametrize(("ttl", "again"), [(2.5, 1), (0, 2)])
async def test_poll_snapshot_shares_and_invalidates_on_a_journal_event(
    sqlite_db, monkeypatch, ttl, again,
) -> None:
    now = utc_naive_now()
    monkeypatch.setattr("dashboard.poll_read.utc_naive_now", lambda: now)
    qid = await seed_tasks()
    snapshot, read = PollRead[int](ttl=ttl), Slow()
    first = asyncio.create_task(snapshot.get(read))
    await read.running(1)
    # The second poll reads its cursor from SQLite before it joins the running
    # computation. Yielding a fixed number of times can release the first early.
    joined = asyncio.Event()
    get = snapshot._read.get

    async def joining(revision, build):
        joined.set()
        return await get(revision, build)

    monkeypatch.setattr(snapshot._read, "get", joining)
    second = asyncio.create_task(snapshot.get(read))
    await asyncio.wait_for(joined.wait(), timeout=5)
    read.free.set()
    assert await asyncio.gather(first, second) == [1, 1]
    assert await snapshot.get(read) == again
    await questions.answer(room="main", task_id="T-held", qid=qid, text="vera.example")
    assert await snapshot.get(read) == again + 1
