"""Exercise the work done per request without hardware-specific timing thresholds."""
from datetime import timedelta

import pytest
from dashboard import tasks_service
from dashboard.console import live_repo
from dashboard.console.inbox import feed, problem_details
from dashboard.console.queue_view import board_view
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
DEPENDENCY_LABELS = {
    "missing": "Не найдена необходимая задача",
    "cancelled": "Необходимая задача отменена",
    "self": "Циклическая зависимость задач",
    "recorded": "Не найдена необходимая задача",
    "expired": "Не найдена необходимая задача",
}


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

    async def tracked(db, rows, now, *, for_display=False, latest_qa=None):
        assert for_display
        seen.extend(row.task_id for row in rows)
        return await original(db, rows, now, for_display=for_display, latest_qa=latest_qa)

    monkeypatch.setattr(tasks_service, "attention_map", tracked)
    tabs = await tasks_service.load_tabs()
    assert seen == ["active"]
    assert {it.attention.state for it in tabs["done"]} == {"done", "cancelled"}


async def test_board_explains_broken_dependencies_and_keeps_recorded_wait(sqlite_db):
    now = utc_naive_now()
    cards = []
    for key, dependency in (("missing", "gone"), ("cancelled", "dropped"), ("self", "self")):
        row = _task(key, "open")
        row.depends_on = [dependency]
        cards.append(row)
    waiting = _task("recorded", "open")
    waiting.depends_on = ["gone"]
    waiting.waiting_reason = "Ждём подтверждения поставщика"
    waiting.waiting_until = now + timedelta(hours=1)
    expired = _task("expired", "open")
    expired.depends_on = ["gone"]
    expired.waiting_reason = "Завершить проверку"
    expired.waiting_until = now - timedelta(hours=1)
    await add(sqlite_db, *cards, waiting, expired, _task("dropped", "cancelled"), _task("manual", "blocked"))
    shown = {row.task_id: row for row in (await board_view(now)).items}
    for key in ("missing", "cancelled", "self", "recorded", "expired"):
        card = shown[key]
        assert card.state == "blocked"
        assert card.state_label == DEPENDENCY_LABELS[key]
        assert card.attention_reason and card.attention_reason.startswith(DEPENDENCY_LABELS[key])
        assert "При блокировке" not in card.attention_reason
    assert waiting.waiting_reason in shown["recorded"].attention_reason
    assert expired.waiting_reason in shown["expired"].attention_reason
    assert shown["manual"].attention_reason == "При блокировке причину не указали."


@pytest.mark.parametrize("source,decision", [("", "open"), ("office", "action")])
async def test_inbox_explains_computed_dependency_without_block_events(sqlite_db, monkeypatch, source, decision):
    now = utc_naive_now()
    cards = []
    for key, dependency in (("missing", "gone"), ("cancelled", "dropped"), ("self", "self")):
        row = _task(key, "open")
        row.depends_on = [dependency]
        cards.append(row)
    waiting = _task("recorded", "open")
    waiting.depends_on = ["gone"]
    waiting.waiting_reason = "Ждём подтверждения поставщика"
    waiting.waiting_until = now + timedelta(hours=1)
    await add(sqlite_db, *cards, waiting, _task("dropped", "cancelled"), _task("manual", "blocked"))

    queried = []
    parked = []
    recent = problem_details._recent_events
    read_parked = problem_details._parked_reasons

    async def track_recent(db, keys):
        queried.extend(keys)
        return await recent(db, keys)

    async def track_parked(db, keys):
        parked.extend(keys)
        return await read_parked(db, keys)

    monkeypatch.setattr(problem_details, "_recent_events", track_recent)
    monkeypatch.setattr(problem_details, "_parked_reasons", track_parked)
    response = await feed.inbox(source, decision, "", "")
    shown = {row["task"]["task_id"]: row["task"] for row in response["items"] if row.get("task")}
    for key in ("missing", "cancelled", "self", "recorded"):
        task = shown[key]
        assert task["state"] == "blocked" and task["group"] == "stuck"
        assert task["problem"]["reason"] == task["attention_reason"]
        assert task["problem"]["reason"].startswith(DEPENDENCY_LABELS[key])
        assert task["problem"]["kind"] == "blocked" and not task["problem"]["unaccepted"]
        assert all(task["problem"][field] is None for field in ("actor", "at", "event_id", "executor"))
    assert waiting.waiting_reason in shown["recorded"]["problem"]["reason"]
    assert shown["recorded"]["wait"] == waiting.waiting_reason
    assert shown["manual"]["problem"]["reason"] == "При блокировке причину не указали."
    assert set(queried) == set(parked) == {("main", "manual")}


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
