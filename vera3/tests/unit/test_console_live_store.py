"""K1 на сервере: дельта очереди по курсору, настройки владельца, etag страницы входящих."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.console import live_hub, live_topics, prefs, queue_changes
from dashboard.console.inbox import feed
from vera_shared.room import tasks

pytestmark = pytest.mark.asyncio


async def test_changes_carry_only_tasks_touched_after_the_cursor(sqlite_db):
    for task_id in ("T-1", "T-2"):
        await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900, title=task_id)
    async with client(console_app()) as c:
        full = (await c.get("/console/api/queue", params={"tab": "active"})).json()
        assert full["cursor"] > 0
        await tasks.claim(room="main", task_id="T-3", agent="claude", lease_seconds=900, title="Новая")
        # дельта перечитывает 64 id ниже курсора (поздний коммит): сдвигаем окно за T-1 и T-2
        delta = (await c.get("/console/api/queue/changes", params={"since": full["cursor"] + 64})).json()
    assert delta["full"] is False and delta["cursor"] > full["cursor"]
    assert [i["task_id"] for i in delta["items"]] == ["T-3"]
    assert delta["removed"] == [] and "all" in delta["done_day"]


async def test_too_many_events_ask_for_a_full_read(sqlite_db, monkeypatch):
    monkeypatch.setattr(queue_changes, "MAX_EVENTS", 1)
    for task_id in ("T-1", "T-2"):
        await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900, title=task_id)
    result = await queue_changes.queue_changes(0)
    assert result.full is True and result.items == []


async def test_vanished_task_is_reported_removed(sqlite_db, monkeypatch):
    await tasks.claim(room="main", task_id="T-1", agent="claude", lease_seconds=900, title="T-1")

    async def nothing(keys, now):
        return []

    monkeypatch.setattr(queue_changes, "load_items", nothing)
    result = await queue_changes.queue_changes(0)
    assert result.removed == [["main", "T-1"]]


async def test_prefs_roundtrip_limit_and_delete(sqlite_db):
    async with client(console_app()) as c:
        empty = (await c.get("/console/api/prefs")).json()
        assert empty == {"prefs": {}, "cursor": ""}
        saved = (await c.put("/console/api/prefs/windows", json={"value": {"inbox": [10, 20, 600, 400]}})).json()
        assert saved["prefs"] == {"windows": {"inbox": [10, 20, 600, 400]}} and saved["cursor"]
        again = (await c.put("/console/api/prefs/windows", json={"value": {"inbox": [0, 0, 1, 1]}})).json()
        assert again["prefs"]["windows"] == {"inbox": [0, 0, 1, 1]}
        big = await c.put("/console/api/prefs/windows", json={"value": "x" * (prefs.MAX_BYTES + 1)})
        assert big.status_code == 413
        bad = await c.put("/console/api/prefs/Bad Key", json={"value": 1})
        assert bad.status_code == 422
        gone = (await c.put("/console/api/prefs/windows", json={"value": None})).json()
        assert gone["prefs"] == {}
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get("/console/api/prefs")).status_code == 401


async def test_topic_probes_follow_prefs(sqlite_db):
    before = await live_topics.probe_all()
    assert set(before) == {"inbox", "prefs"}
    async with client(console_app()) as c:
        await c.put("/console/api/prefs/area", json={"value": "work"})
    assert (await live_topics.probe_all())["prefs"] != before["prefs"]


async def test_inbox_etag_answers_unchanged_without_body(sqlite_db, monkeypatch):
    page = {"items": [{"id": "1"}], "next": None, "counts": {}}

    async def fake(*_args, **_kwargs):
        return page

    monkeypatch.setattr(feed, "inbox", fake)
    async with client(console_app()) as c:
        first = (await c.get("/console/api/inbox")).json()
        assert first["items"] == [{"id": "1"}] and first["etag"]
        same = (await c.get("/console/api/inbox", params={"since": first["etag"]})).json()
        assert same == {"unchanged": True, "etag": first["etag"]}
        page["items"] = [{"id": "2"}]
        changed = (await c.get("/console/api/inbox", params={"since": first["etag"]})).json()
    assert changed["items"] == [{"id": "2"}] and changed["etag"] != first["etag"]


async def test_hub_wakes_waiters_and_counts_topics():
    seen = live_hub.version()
    await live_hub.bump("inbox")
    assert await live_hub.wait_since(seen, 0.01) == seen + 1
    assert live_hub.topic_versions()["inbox"] >= 1
    assert await live_hub.wait_since(seen + 1, 0.01) == seen + 1
