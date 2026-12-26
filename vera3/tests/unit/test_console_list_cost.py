"""Exercise the work done per request without hardware-specific timing thresholds."""
import pytest
from dashboard import tasks_service
from dashboard.console import live_repo
from dashboard.console.inbox import feed
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks

pytestmark = pytest.mark.asyncio


def _task(key, state="done"):
    return RoomTaskRow(room="main", task_id=key, created_by="agent", project="personal", status=state,
                       title=key, last_progress_text="Итог")


async def test_inbox_masks_only_visible_archive_cards(sqlite_db, monkeypatch):
    await add(sqlite_db, event(10), _task("vera-inbox-10"), _task("active", "open"),
              *(_task(f"closed-{i}") for i in range(60)))
    queue_item = feed.queue_item
    seen = []

    def tracked(raw, *args):
        seen.append(raw.row.task_id)
        return queue_item(raw, *args)

    monkeypatch.setattr(feed, "queue_item", tracked)
    opened = await feed.inbox("", "open", "", "")
    assert seen == ["active"]
    assert opened["counts"]["open"] == 1
    assert next(s for s in opened["sources"] if s["id"] == "office")["count_24h"] == 61
    seen.clear()
    history = await feed.inbox("", "history", "", "")
    assert seen == ["active", "vera-inbox-10"]
    assert history["items"][0]["task"]["progress"] == "Итог"
    archive = await feed.inbox("office", "action", "closed-59", "")
    assert [m["task"]["task_id"] for m in archive["items"]] == ["closed-59"]


async def test_board_attention_queries_skip_terminal_history(sqlite_db, monkeypatch):
    await add(sqlite_db, _task("active", "open"), _task("complete"), _task("dropped", "cancelled"))
    original = tasks_service.attention_map
    seen = []

    async def tracked(db, rows, now, *, for_display=False):
        assert for_display
        seen.extend(row.task_id for row in rows)
        return await original(db, rows, now, for_display=for_display)

    monkeypatch.setattr(tasks_service, "attention_map", tracked)
    tabs = await tasks_service.load_tabs()
    assert seen == ["active"]
    assert {it.attention.state for it in tabs["done"]} == {"done", "cancelled"}


async def test_cursor_skips_events_for_removed_tasks(sqlite_db):
    async with sqlite_db() as db:
        assert await live_repo.last_event_id(db) == 0
    await tasks.claim(room="main", task_id="first", agent="claude", lease_seconds=900, title="First")
    async with sqlite_db() as db:
        first = await live_repo.last_event_id(db)
        assert first > 0
    await tasks.claim(room="main", task_id="next", agent="claude", lease_seconds=900, title="Next")
    async with sqlite_db() as db:
        assert await live_repo.last_event_id(db) > first
        await db.delete(await db.get(RoomTaskRow, ("main", "next")))
    async with sqlite_db() as db:
        assert await live_repo.last_event_id(db) == first
