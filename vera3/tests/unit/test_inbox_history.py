"""Поток событий не меняет круг источников автоматического диспетчера."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import feed
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def test_inbox_full_history_without_duplicate_tasks(sqlite_db):
    at = utc_naive_now() - timedelta(days=90)
    await add(sqlite_db, *(event(n, at=at, source="gmail") for n in range(1, 34)),
              event(34, status="hidden"), event(35, meta={"from_me": True}),
              event(36, project="itstep"),
              RoomTaskRow(room="main", task_id="test-office", created_by="test", status="open"))
    first = await feed.inbox("", "history", "", "")
    second = await feed.inbox("", "history", "", first["next"])
    assert first["items"][0]["decision"] == "work"
    assert not first["items"][0]["can_create"]
    ids = [int(row["id"]) for row in first["items"] + second["items"]]
    assert ids == [36, *range(33, 0, -1)]
    assert second["next"] is None
    match = await feed.inbox("gmail", "history", "private 28", "")
    assert [item["id"] for item in match["items"]] == ["28"]


async def test_inbox_technical_events_read_only(sqlite_db):
    await add(sqlite_db, event(1, source="monitor"), event(2, source="deploy"),
              event(3, source="health"), event(4, source="monitor", status="hidden"))
    assert not await repo.events(dispatch=True)
    assert not await repo.events(ident=1)
    for channel, view in (("", ""), ("system", "history")):
        data = await feed.inbox(channel, view, "", "")
        assert {item["id"] for item in data["items"]} == {"1", "2", "3"}
        assert all(row["source"] == "system" and row["decision"] == "memory"
                   and not row["can_create"] for row in data["items"])
        tile = next(t for t in data["sources"] if t["id"] == "system")
        assert tile["count_24h"] == 3
