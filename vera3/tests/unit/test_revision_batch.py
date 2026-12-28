"""Revision polling revalidates only the cards selected before the network call."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, call

import pytest
from dashboard.console import github_facts, revision_repo, revision_sync
from dashboard.console.task_links import links
from sqlalchemy import select
from test_console_queue_cost import NOW, _card, reads
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

pytestmark = pytest.mark.asyncio
FACTS = {"state": "open", "sha": "b" * 40, "ci": "success"}


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    monkeypatch.setattr(revision_sync, "_next", 0)
    monkeypatch.setattr(revision_sync, "utc_naive_now", lambda: NOW)
    read = AsyncMock(return_value=FACTS)
    monkeypatch.setattr(github_facts, "read", read)
    return read


async def recipients(sqlite_db):
    async with sqlite_db() as db:
        return sorted((e.room, e.task_id, e.data["repo"], e.data["pr"])
                      for e in await db.scalars(select(Event).where(Event.kind == "metadata_updated")))


@pytest.mark.parametrize("count", [4, 40, 200])
async def test_batch_cost(sqlite_db, github, count):
    async with sqlite_db() as db:
        db.add_all([_card(f"q{i}", "open", timedelta(hours=1), project="muai", auto_pickup=True,
                          last_progress_text=f"muai#{100+i}" if i < 4 else "") for i in range(count)])
    with reads() as cost:
        await revision_sync.sync()
    assert github.await_args_list == [call("muai", 100+i) for i in range(4)]
    assert await recipients(sqlite_db) == [("main", f"q{i}", "muai", 100+i) for i in range(4)]
    assert cost["queries"] <= 23 and cost["cards"] <= count + 4


async def test_links_during_http(sqlite_db, github):
    async with sqlite_db() as db:
        for key in ("keep", "private", "done", "cancelled", "unlink", "new"):
            db.add(_card(key, "open", timedelta(hours=1), last_progress_text="" if key == "new" else "muai#1"))
        db.add(_card("keep", "open", timedelta(hours=1), room="second", last_progress_text="muai#1 AIbroker#1"))

    async def read(repo, number):
        if repo == "muai":
            async with sqlite_db() as db:
                (await db.get(Task, ("main", "private"))).personal = True
                for status in ("done", "cancelled"):
                    (await db.get(Task, ("main", status))).status = status
                (await db.get(Task, ("main", "unlink"))).last_progress_text = ""
                (await db.get(Task, ("main", "new"))).last_progress_text = "muai#1"
        return FACTS

    github.side_effect = read
    await revision_sync.sync()
    expected = [("main", "keep", "muai", 1), ("second", "keep", "AIbroker", 1), ("second", "keep", "muai", 1)]
    assert await recipients(sqlite_db) == expected
    async with sqlite_db() as db:
        linked = links(await db.get(Task, ("main", "new")), None)
        assert (await revision_repo.snapshots(db, linked))["muai", 1].facts == FACTS
    targets = dict(await revision_repo.pending(NOW))
    pair = ("muai", 1)
    assert ("main", "new") in targets[pair]
    await revision_repo.save(pair, NOW + timedelta(minutes=6), FACTS, targets[pair])
    await revision_repo.save(pair, NOW, {"sha": "c" * 40}, targets[pair])
    assert await recipients(sqlite_db) == expected


async def test_retry_and_limit(sqlite_db, github, monkeypatch):
    async with sqlite_db() as db:
        db.add(_card("many", "open", timedelta(hours=1), last_progress_text="muai#1 muai#2 muai#3 muai#4 muai#5"))
    limit = revision_sync.office_qa_github.Later("limit", 600)
    github.side_effect = [TimeoutError(), FACTS, FACTS, FACTS, FACTS, limit]
    await revision_sync.sync()
    assert await recipients(sqlite_db) == [("main", "many", "muai", i) for i in range(1, 5)]
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setattr(revision_sync, "_next", 0)
    monkeypatch.setattr(revision_sync, "utc_naive_now", lambda: NOW + timedelta(minutes=6))
    await revision_sync.sync()
    await revision_sync.sync()
    assert github.await_args_list == [call("muai", i) for i in range(1, 6)]
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    monkeypatch.setattr(revision_sync, "_next", 0)
    await revision_sync.sync()
    assert github.await_count == 6 and github.await_args == call("muai", 1)
    assert await recipients(sqlite_db) == [("main", "many", "muai", i) for i in range(1, 6)]


async def test_signal_on_freshness_transitions(sqlite_db):
    async with sqlite_db() as db:
        db.add(_card("watch", "open", timedelta(hours=1), last_progress_text="muai#1"))
    (pair, candidates), = await revision_repo.pending(NOW)
    for minute, facts, count in (
        (0, None, 1), (1, None, 1), (2, FACTS, 2),
        (5, None, 3), (6, None, 3), (7, FACTS, 4), (8, FACTS, 4),
        (24, FACTS, 5), (40, None, 6), (60, None, 6),
    ):
        await revision_repo.save(pair, NOW + timedelta(minutes=minute), facts, candidates)
        assert await recipients(sqlite_db) == [("main", "watch", "muai", 1)] * count


async def test_cancellation_preserves_previous_save(sqlite_db, github):
    async with sqlite_db() as db:
        db.add(_card("many", "open", timedelta(hours=1), last_progress_text="muai#1 muai#2 muai#3"))
    github.side_effect = [FACTS, asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await revision_sync.sync()
    assert github.await_count == 2
    assert await recipients(sqlite_db) == [("main", "many", "muai", 1)]
    assert [pair for pair, _ in await revision_repo.pending(NOW - timedelta(minutes=5))] == [
        ("muai", 2), ("muai", 3)]
