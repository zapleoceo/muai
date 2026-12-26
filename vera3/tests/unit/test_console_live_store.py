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


async def test_active_board_delta_counts_closed_without_returning_the_card(sqlite_db):
    opened = await tasks.claim(room="main", task_id="board-test", agent="claude",
                               lease_seconds=900, title="Проверка доски")
    async with client(console_app()) as c:
        board = (await c.get("/console/api/queue/board")).json()
        assert board["completed_count"] == 0 and [i["task_id"] for i in board["items"]] == ["board-test"]
        await tasks.release(room="main", task_id="board-test", agent="claude",
                            fencing_token=opened["fencing_token"], status="done")
        query = {"since": board["cursor"], "active_only": "true"}
        delta = (await c.get("/console/api/queue/changes", params=query)).json()
    assert delta["completed_count"] == 1
    assert delta["items"] == [] and delta["removed"] == [["main", "board-test"]]


async def test_prefs_roundtrip_limit_and_delete(sqlite_db):
    async with client(console_app()) as c:
        empty = (await c.get("/console/api/prefs")).json()
        assert empty == {"prefs": {}, "versions": {}, "cursor": ""}
        saved = (await c.put("/console/api/prefs/board", json={"value": {"inbox": [10, 20, 600, 400]}})).json()
        assert saved["prefs"] == {"board": {"inbox": [10, 20, 600, 400]}} and saved["cursor"]
        again = (await c.put("/console/api/prefs/board", json={"value": {"inbox": [0, 0, 1, 1]}})).json()
        assert again["prefs"]["board"] == {"inbox": [0, 0, 1, 1]}
        big = await c.put("/console/api/prefs/board", json={"value": "x" * (prefs.MAX_BYTES + 1)})
        assert big.status_code == 413
        bad = await c.put("/console/api/prefs/Bad Key", json={"value": 1})
        assert bad.status_code == 422
        gone = (await c.put("/console/api/prefs/board", json={"value": None})).json()
        assert gone["prefs"] == {}
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get("/console/api/prefs")).status_code == 401


async def test_prefs_edit_from_a_second_tab_is_refused_not_lost(sqlite_db):
    """Обе вкладки видели одну версию: правка второй, сделанная по устаревшей версии, — 409, первая цела."""
    url = "/console/api/prefs/board"
    async with client(console_app()) as tab_a, client(console_app()) as tab_b:
        created = await tab_a.put(url, json={"value": {"column": "work"}, "updated_at": None})
        assert created.status_code == 200
        seen = created.json()["versions"]["board"]
        assert (await tab_b.get("/console/api/prefs")).json()["versions"]["board"] == seen
        first = await tab_a.put(url, json={"value": {"column": "done"}, "updated_at": seen})
        assert first.status_code == 200 and first.json()["versions"]["board"] != seen
        late = await tab_b.put(url, json={"value": {"column": "me"}, "updated_at": seen})
        assert late.status_code == 409 and "другой вкладке" in late.json()["detail"]
        stored = (await tab_b.get("/console/api/prefs")).json()
        assert stored["prefs"]["board"] == {"column": "done"}
        # по свежей версии правка проходит; удаление по устаревшей тоже отказ
        fresh = stored["versions"]["board"]
        assert (await tab_b.put(url, json={"value": None, "updated_at": seen})).status_code == 409
        again = await tab_b.put(url, json={"value": {"column": "me"}, "updated_at": fresh})
        assert again.status_code == 200 and again.json()["prefs"]["board"] == {"column": "me"}
        # «настройки не было» (null), а она уже есть — тоже отказ, а не перезапись
        assert (await tab_a.put(url, json={"value": {"column": "x"}, "updated_at": None})).status_code == 409
        gone = await tab_a.put(url, json={"value": None, "updated_at": again.json()["versions"]["board"]})
        assert gone.status_code == 200 and "board" not in gone.json()["prefs"]


async def test_prefs_repeat_with_current_version_writes_nothing(sqlite_db):
    url = "/console/api/prefs/area"
    async with client(console_app()) as c:
        saved = (await c.put(url, json={"value": "work", "updated_at": None})).json()
        same = (await c.put(url, json={"value": "work", "updated_at": saved["versions"]["area"]})).json()
    assert same["versions"] == saved["versions"] and same["cursor"] == saved["cursor"]


async def test_prefs_old_client_without_version_writes_as_before(sqlite_db):
    url = "/console/api/prefs/area"
    async with client(console_app()) as c:
        await c.put(url, json={"value": "work"})
        over = await c.put(url, json={"value": "personal"})
        assert over.status_code == 200 and over.json()["prefs"]["area"] == "personal"
        assert (await c.put(url, json={"value": None})).json()["prefs"] == {}
        bad = await c.put(url, json={"value": "work", "updated_at": "не время"})
        assert bad.status_code == 422


async def test_topic_probes_follow_prefs(sqlite_db):
    before = await live_topics.probe_all()
    assert set(before) == {"inbox", "inbox_feed", "prefs", "hub", "presence"}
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


async def test_queue_cursor_is_read_before_rows_so_a_racing_event_reaches_the_delta(sqlite_db, monkeypatch):
    from dashboard.console import queue_view

    real = queue_view.load_queue

    async def racing(now, **filters):
        rows = await real(now, **filters)
        # событие между чтением курсора и строк: в снимок не попало, в дельту обязано
        await tasks.claim(room="main", task_id="T-race", agent="claude", lease_seconds=900, title="Гонка")
        return rows

    monkeypatch.setattr(queue_view, "load_queue", racing)
    view = await queue_view.queue_view("active")
    assert "T-race" not in [i.task_id for i in view.items]
    delta = await queue_changes.queue_changes(view.cursor)
    assert "T-race" in [i.task_id for i in delta.items]


async def test_late_commit_below_the_window_is_detected(sqlite_db, monkeypatch):
    from dashboard.console import live

    counts = iter([5, 5, 5, 6, 6])

    async def between(_s, _low, _high):
        return next(counts)

    monkeypatch.setattr(live.live_repo, "events_between", between)
    cursor = live._Cursor(at=5000)
    assert await live._late_commit(cursor) is False      # первое окно запомнено
    assert await live._late_commit(cursor) is False      # прошлое окно без изменений
    assert await live._late_commit(cursor) is True       # в прошлом окне стало больше событий


async def frames_until_resync(monkeypatch, cause: str) -> list[str]:
    from contextlib import aclosing

    from dashboard.console import live

    async def never() -> bool:
        return False

    async def always() -> bool:
        return True

    if cause == "late":
        async def late(_cursor):
            return True
        monkeypatch.setattr(live, "_late_commit", late)
    out: list[str] = []
    async with aclosing(live.change_stream(None, never, always, poll_s=0, heartbeat_s=999)) as stream:
        out.append(await stream.__anext__())
        if cause == "listen":
            monkeypatch.setattr(live_hub, "_reconnects", live_hub.reconnects() + 1)
        out.append(await stream.__anext__())
    return out


@pytest.mark.parametrize("cause", ["late", "listen"])
async def test_lost_signals_force_a_resync_frame(sqlite_db, monkeypatch, cause):
    _hello, frame = await frames_until_resync(monkeypatch, cause)
    assert "event: resync" in frame and '"topic":"*"' in frame
