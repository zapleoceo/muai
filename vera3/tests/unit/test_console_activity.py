"""Лента рабочего стола по журналу Офиса, без личной переписки."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app, seed_tasks
from sqlalchemy import delete
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

URL = "/console/api/activity"
AT = datetime(2026, 12, 16, 4)


def task(key: str, room: str = "main", **kwargs) -> Task:
    return Task(room=room, task_id=key, created_by="codex", **kwargs)


def event(key: str, kind: str, body: str | None = None, *, room: str = "main",
          seconds: int = 0) -> Event:
    return Event(room=room, task_id=key, kind=kind, text=body, agent="codex",
                 session="PM", at=AT + timedelta(seconds=seconds))


@pytest.mark.asyncio
async def test_activity_requires_owner_and_is_not_cached(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(URL)).status_code == 401
    async with client(app) as c:
        response = await c.get(URL)
    assert response.json()["items"] == []
    assert response.json()["generated_at"].endswith("Z")
    assert "no-store" in response.headers["cache-control"]


@pytest.mark.asyncio
async def test_real_progress_and_transition_links_without_question_bodies(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as c:
        response = await c.get(URL)
        rows = response.json()["items"]
        assert {"claimed", "progress", "question", "answered", "released"} <= {
            item["kind"] for item in rows}
        item = next(item for item in rows if item["kind"] == "progress")
        card = await c.get(f"/console/api/tasks/{item['room']}/{item['task_id']}")
    assert card.status_code == 200
    assert (item["agent"], item["session"], item["title"]) == ("claude", "s-1", "Выкатить пульт")
    assert item["text"].startswith("собран API")
    assert item["label"] == "Отчёт о работе"
    assert all(not r["text"] for r in rows if r["kind"] != "progress")
    assert not any(word in str(rows) for word in ("abcdef123456", "8080", "Какой порт?", "Какой домен?"))


@pytest.mark.asyncio
async def test_activity_drops_foreign_work_and_orphan_events_even_with_same_id(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "desk")
    async with get_session() as db:
        db.add_all([task("a", "desk", title="Личный пульт"), task("a", title="Чужая карточка"),
                    task("b", "desk", project="IT STEP"), task("c", "desk", refs=["https://gitlab.example"]),
                    task("STEP-7", "desk"), task("d", "desk", paths=["D:/Projects/SinHRM/app"])])
        db.add(event("a", "progress", "Вне офиса"))
        db.add(task("token=hidden-secret", "desk"))
        db.add(event("token=hidden-secret", "claimed", room="desk"))
        for key in ("a", "b", "c", "d", "STEP-7", "missing"):
            db.add(event(key, "done", room="desk"))
    async with client(console_app()) as c:
        items = (await c.get(URL)).json()["items"]
        assert [(i["room"], i["title"], i["label"]) for i in items] == [
            ("desk", "Личный пульт", "Задача выполнена")]
        async with get_session() as db:
            await db.execute(delete(Task).where(Task.room == "desk", Task.task_id == "a"))
        assert (await c.get(URL)).json()["items"] == []


@pytest.mark.asyncio
async def test_activity_orders_by_timestamp_and_id_and_keeps_distinct_transitions(sqlite_db):
    async with get_session() as db:
        db.add_all([task("a"), task("b"), event("a", "progress", "готово", seconds=2),
                    event("a", "blocked", seconds=1), event("a", "progress", "готово"),
                    event("a", "heartbeat"), event("b", "progress", "готово"),
                    event("a", "progress", "  готово  "), event("a", "progress", " ")])
    async with client(console_app()) as c:
        rows = (await c.get(URL)).json()["items"]
    assert [(r["task_id"], r["kind"]) for r in rows] == [
        ("a", "progress"), ("a", "blocked"), ("a", "progress"), ("b", "progress")]
    assert rows[0]["at"] == "2026-12-16T04:00:02Z"


@pytest.mark.asyncio
async def test_activity_limits_after_dedup_and_redacts_before_shortening(sqlite_db):
    async with get_session() as db:
        db.add(task("a", title="Пароль: hidden-secret"))
        db.add_all(event("a", "progress", f"шаг {n}") for n in range(40))
        db.add_all(event("a", "progress", "повтор") for _ in range(95))
        row = event("a", "progress", "X" * 225 + "".join((' token=', 'verylong', 'tokenval', 'ue123456', '789', ' ')) + "x" * 80)
        row.account, row.data = "never-show-account", {"extra": "never-show-extra"}
        row.session = "user password=never-show-session"
        db.add(row)
    async with client(console_app()) as c:
        items = (await c.get(URL)).json()["items"]
    assert len(items) == 35
    assert len(items[0]["text"]) == 240 and items[0]["text"].endswith("…")
    assert items[1]["text"] == "повтор"
    assert items[-1]["text"] == "шаг 7"
    assert set(items[0]) == {"id", "at", "room", "task_id", "title", "kind", "label",
                             "agent", "session", "text"}
    assert not any(x in str(items) for x in ("never-show", "hidden-secret", "verylong"))


@pytest.mark.asyncio
async def test_activity_reads_only_cards_of_recent_events_and_each_once(sqlite_db, monkeypatch):
    """Личное событие находится и под сотнями рабочих; карточки без свежих событий не читаются."""
    from dashboard.console import activity_repo

    asked = []
    original = activity_repo.cards

    async def spy(db, room, task_ids):
        asked.append(set(task_ids))
        return await original(db, room, task_ids)

    monkeypatch.setattr(activity_repo, "cards", spy)
    monkeypatch.setattr(activity_repo, "PAGE", 8)
    async with get_session() as db:
        db.add_all([task("mine", title="Личное"), task("work", project="IT STEP"),
                    *(task(f"old-{n}") for n in range(20))])
        # Одинаковое время у всех: граница страницы проходит между номерами событий.
        db.add(event("mine", "done"))
        db.add_all(event("work", "progress", f"шаг {n}") for n in range(50))
    async with client(console_app()) as c:
        items = (await c.get(URL)).json()["items"]
    assert asked == [{"work"}, {"mine"}]
    assert [(i["task_id"], i["label"]) for i in items] == [("mine", "Задача выполнена")]


@pytest.mark.asyncio
async def test_pages_give_every_event_once_in_order(sqlite_db, monkeypatch):
    from dashboard.console import activity_repo

    monkeypatch.setattr(activity_repo, "PAGE", 3)
    async with get_session() as db:
        db.add(task("a"))
        db.add_all(event("a", "progress", str(n), seconds=n // 4) for n in range(25))
    async with get_session() as db:
        rows = [row async for page in activity_repo.event_pages(db, "main", ["progress"]) for row in page]
    assert [row[-1] for row in rows] == [str(n) for n in reversed(range(25))]
