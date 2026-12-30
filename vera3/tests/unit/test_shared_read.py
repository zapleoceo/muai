"""Polls of the desktop that overlap compute the board once; a reader behind a new event computes anew."""
from __future__ import annotations

import asyncio

import pytest
from console_kit import seed_tasks
from dashboard import tasks_service
from dashboard.console.attention_summary import attention_summary
from dashboard.console.owner_questions import owner_questions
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
    # The answer is a new journal event: the next poll does not wait for or reuse an older read.
    free.clear()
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
