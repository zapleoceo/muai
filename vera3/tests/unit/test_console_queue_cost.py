"""Очередь, «Застряло», проверка карточки и телеметрия читают только нужное, а ответ тот же, что раньше."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard import tasks_service
from dashboard.console import actions, office_telemetry, queue_view, stuck, stuck_view
from dashboard.console.areas import area_of, load_rules
from dashboard.console.office_telemetry_snapshot import Snapshots
from dashboard.console.queue_changes import queue_changes
from dashboard.console.queue_filter import canonical_project
from dashboard.console.waits import item_stages
from dashboard.office_voice_delivery import CHECK
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.engine import Engine
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.voice_help.policy import AGENT, help_task_id

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 25, 12, 0)
ARCHIVE = 560   # больше CLOSED_LIMIT


@contextmanager
def reads():
    """Счётчик запросов и строк room_tasks, собранных целиком."""
    seen = {"queries": 0, "cards": 0}

    def query(*_args):
        seen["queries"] += 1

    def card(_row, _context):
        seen["cards"] += 1

    event.listen(Engine, "after_cursor_execute", query)
    event.listen(RoomTaskRow, "load", card)
    try:
        yield seen
    finally:
        event.remove(Engine, "after_cursor_execute", query)
        event.remove(RoomTaskRow, "load", card)


def _card(key: str, status: str, age: timedelta, **values) -> RoomTaskRow:
    return RoomTaskRow(**{"room": "main", "task_id": key, "created_by": "dot", "title": key, "status": status,
                          "updated_at": NOW - age, "created_at": NOW - age, **values})


@pytest.mark.parametrize("active_only", [True, False])
async def test_empty_delta_counts_without_loading_closed_cards(sqlite_db, active_only):
    async with sqlite_db() as s:
        s.add_all(_card(f"open-{n}", "open", timedelta(hours=2), project="muai") for n in range(40))
        s.add_all(_card(f"done-{n}", "done", timedelta(minutes=n + 1), project="muai") for n in range(200))
    with reads() as cost:
        delta = await queue_changes(0, NOW, active_only=active_only)
    assert not delta.full and not delta.items and not delta.removed
    assert delta.done_projects == {"all": {"muai": 200}, "personal": {"muai": 200}, "work": {}}
    assert delta.completed_count == (200 if active_only else None)
    assert cost["queries"] <= (3 if active_only else 2)
    assert cost["cards"] == 0


async def test_delta_rechecks_area_and_time_without_new_events(sqlite_db, monkeypatch):
    day = queue_view.DONE_DAY
    tick = timedelta(microseconds=1)
    async with sqlite_db() as s:
        s.add_all([
            _card("edge", "done", day, project="edge"),
            _card("old", "done", day + tick),
            _card("future", "done", -tick),
            _card("skip", "cancelled", tick),
            _card("SIN-4", "done", tick),
            _card("ref", "done", tick, refs=[{"ref": "https://gitlab.itstep.org/x"}]),
            _card("path", "done", tick, paths=["D:/projects/SintOS"]),
            _card("other", "done", tick, room="other", project="custom"),
        ])
    for now, extra in ((NOW, ""), (NOW + tick, ",custom")):
        monkeypatch.setenv("CONSOLE_WORK_PROJECTS", "SintOS" + extra)
        recent = await tasks_service.load_recent_done(now, now - day)
        expected = queue_view.done_projects(recent, now, load_rules())
        result = await queue_changes(0, now, active_only=True)
        assert result.done_projects == expected
        assert result.done_day == queue_view.done_day(expected)
        assert result.completed_count == 7
        assert result.done_day["work"] == (4 if extra else 3)
        assert ("edge" in result.done_projects["all"]) == (now == NOW)


async def test_delta_checks_real_delivery_binding_and_close_time(sqlite_db, monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", "voice-test")
    key = help_task_id("pending")
    async with sqlite_db() as s:
        for room in ("voice-test", "other"):
            s.add(_card(key, "done", timedelta(hours=1), room=room, created_by=AGENT,
                        refs=[{"kind": "voice_command", "ref": "pending"}]))
            s.add(RoomTaskEventRow(room=room, task_id=key, kind="done", at=NOW - queue_view.DONE_DAY))
        jira = help_task_id("jira")
        s.add(_card(jira, "done", timedelta(hours=1), room="voice-test", created_by=AGENT,
                    refs=[{"kind": "voice_command", "ref": "jira"}], paths=["D:/projects/SintOS"]))
        s.add(RoomTaskEventRow(room="voice-test", task_id=jira, kind="done", at=NOW - timedelta(hours=1)))
    # Neither the same id in another room nor a Jira-only task has a voice delivery.
    for now, count in ((NOW, 2), (NOW + timedelta(microseconds=1), 3)):
        recent = await tasks_service.load_recent_done(now, now - queue_view.DONE_DAY)
        with reads() as cost:
            result = await queue_changes(1000, now, active_only=True)
        assert cost["cards"] == 0
        assert result.completed_count == result.done_day["all"] == count
        assert result.done_day["work"] == 1
        assert result.completed_count == await tasks_service.completed_count(recent)


async def test_delta_requires_a_session(sqlite_db):
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get("/console/api/queue/changes?since=0")).status_code == 401


async def _seed(db) -> None:
    projects = ["muai", "Vera", "vera ", "SintOS", None, "", "academy"]
    rows = [_card(f"old-{n}", "cancelled" if n % 5 == 0 else "done", timedelta(days=2, minutes=n),
                  project=projects[n % 7], priority=n % 4,
                  last_progress_at=NOW - timedelta(days=9 - n % 5) if n % 3 else None,
                  refs=[{"kind": "url", "ref": "https://gitlab.itstep.org/x"}] if n % 11 == 0 else [])
            for n in range(ARCHIVE)]
    rows += [_card(f"day-{n}", "cancelled" if n % 4 == 0 else "done", timedelta(hours=n), project=projects[n % 7])
             for n in range(1, 24)]
    rows += [_card(f"open-{n}", ("open", "in_progress", "blocked")[n % 3], timedelta(hours=n),
                   project=projects[n % 7], room="main" if n % 6 else "other",
                   paths=["D:/Projects/SintOS/api"] if n % 5 == 0 else []) for n in range(21)]
    rows += [_card("SIN-7", "open", timedelta(hours=1), project="muai"),
             _card("ahead", "done", timedelta(hours=-1), project="muai")]
    async with db() as s:
        s.add_all(rows)


async def _before(tab: str, area, project, ignore_case: bool) -> tuple[dict, dict, list[tuple[str, str]]]:
    """Прежний расчёт: все карточки в память, фильтр в Python, потом обрезка."""
    rules = load_rules()
    key = canonical_project(project) if ignore_case and project is not None else project

    def fits(item) -> bool:
        name = item.row.project or ""
        name = canonical_project(name) if ignore_case else name
        return (key is None or name == key) and (area is None or area_of(item.row, rules) == area)

    tabs = {k: [i for i in v if fits(i)] for k, v in (await tasks_service.load_tabs(NOW)).items()}
    recent = [i for i in await tasks_service.load_recent_done(NOW, NOW - queue_view.DONE_DAY) if fits(i)]
    items = tabs["me"] + tabs["work"] if tab == "active" else tabs[tab]
    if tab == "done":
        today = [i for i in recent if queue_view.is_closed_24h(i, NOW)]
        today.sort(key=lambda i: (i.row.room, i.row.task_id))
        today.sort(key=lambda i: i.row.updated_at, reverse=True)
        items = (today + [i for i in items if not queue_view.is_closed_24h(i, NOW)])[:queue_view.DONE_LIMIT]
    return ({k: len(v) for k, v in tabs.items()}, queue_view.done_projects(recent, NOW, rules),
            [(i.row.room, i.row.task_id) for i in items])


@pytest.mark.parametrize(("area", "project", "ignore_case"), [
    (None, None, False), (None, "muai", False), (None, "vera", True), (None, "", False), (None, "нет/такого", True),
    ("work", None, False), ("personal", None, True), ("work", "muai", True), (None, "ghost", True)])
async def test_answer_is_the_same_as_with_all_cards_in_memory(sqlite_db, area, project, ignore_case):
    await _seed(sqlite_db)
    for tab in ("work", "me", "active", "done"):
        view = await queue_view.queue_view(tab, NOW, area, project, ignore_project_case=ignore_case)
        counts, projects, items = await _before(tab, area, project, ignore_case)
        assert (view.counts, view.done_projects) == (counts, projects), tab
        assert [(i.room, i.task_id) for i in view.items] == items, tab


async def test_queue_and_stuck_do_not_build_the_archive(sqlite_db, monkeypatch):
    await _seed(sqlite_db)
    open_cards, day = 22, 18 + 1           # незакрытые и завершённые за сутки, с «ahead»
    with reads() as before:
        await tasks_service.load_tabs(NOW)
        await tasks_service.load_recent_done(NOW, NOW - queue_view.DONE_DAY)
    assert before["cards"] >= 500 + open_cards
    with reads() as work:
        await queue_view.queue_view("work", NOW)
    assert work["cards"] <= open_cards + day
    with reads() as filtered:
        await queue_view.queue_view("work", NOW, "work", "muai", ignore_project_case=True)
    assert filtered["cards"] < work["cards"] / 2
    with reads() as done:
        await queue_view.queue_view("done", NOW)
    assert done["cards"] <= open_cards + day + queue_view.DONE_LIMIT
    monkeypatch.setattr(stuck_view, "utc_naive_now", lambda: NOW)
    with reads() as stuck_reads:
        view = await stuck_view.stuck_view()
    assert stuck_reads["cards"] <= open_cards + day
    tabs = await tasks_service.load_tabs(NOW)
    items = [*tabs["me"], *tabs["work"]]
    groups = [g for _, g in stuck.assign(items, NOW, await item_stages(items, NOW))]
    assert {g.key: g.count for g in view.areas["all"].groups if g.count} == {g: groups.count(g) for g in set(groups)}


async def _deliver(monkeypatch, keys: list[str]) -> None:
    found = {("main", key) for key in keys}

    async def delivery(_s, rows, _now):
        return {k: CHECK for k in ((r.room, r.task_id) for r in rows) if k in found}

    monkeypatch.setattr(tasks_service, "load_voice_delivery", delivery)
    monkeypatch.setattr(tasks_service.tasks_repo, "closed_times", AsyncMock(return_value=dict.fromkeys(found, NOW)))


async def test_delivering_cards_outside_the_archive_do_not_shrink_its_count(sqlite_db, monkeypatch):
    async with sqlite_db() as s:
        s.add_all([_card(f"day-{n}", "done", timedelta(minutes=n)) for n in range(6)])
    monkeypatch.setattr(tasks_service.tasks_repo, "CLOSED_LIMIT", 4)
    await _deliver(monkeypatch, ["day-1", "day-5"])
    view = await queue_view.queue_view("done", NOW)
    assert view.counts["done"] == 3                # 4 последних закрытия без доставляемой day-1


async def test_card_closed_during_the_request_waits_for_its_delivery(sqlite_db, monkeypatch):
    async with sqlite_db() as s:
        s.add(_card("ahead", "done", timedelta(seconds=-5)))
    await _deliver(monkeypatch, ["ahead"])
    view = await queue_view.queue_view("done", NOW)
    assert (view.items, view.counts["done"], view.counts["work"]) == ([], 0, 1)


async def test_stuck_keeps_the_priority_order_of_equal_cards(sqlite_db):
    async with sqlite_db() as s:
        s.add_all([_card(f"open-{n}", "open", timedelta(hours=1), priority=3 - n) for n in range(4)])
    tabs = await tasks_service.load_tabs(NOW)
    assert ([i.row.task_id for i in await tasks_service.load_open(NOW)]
            == [i.row.task_id for i in [*tabs["me"], *tabs["work"]]] == ["open-3", "open-2", "open-1", "open-0"])


async def test_write_checks_the_card_with_one_query(sqlite_db):
    await _seed(sqlite_db)
    [before_write] = actions.TASK_WRITE
    with reads() as full:
        await actions.full_task("main", "open-1")
    with reads() as check:
        await before_write.dependency("main", "open-1")
    assert check == {"queries": 1, "cards": 0} and full["queries"] > 5
    with pytest.raises(HTTPException) as missing:
        await before_write.dependency("main", "нет такой")
    assert missing.value.status_code == 404


async def test_telemetry_is_computed_once_per_five_minutes(sqlite_db, monkeypatch):
    office_telemetry.snapshots.clear()
    clock = [1000.0]
    monkeypatch.setattr("dashboard.console.office_telemetry_snapshot.monotonic", lambda: clock[0])
    url = "/console/api/office/telemetry"
    async with client(console_app()) as c:
        first = (await c.get(url)).json()
        with reads() as again:
            assert (await c.get(url)).json() == first       # и момент снимка `now` тот же
        await c.get(url, params={"period": "7d"})
        monkeypatch.setenv("STALL_EXCLUDE_PROJECTS", "muai")
        with reads() as other_scope:
            await c.get(url)
        clock[0] += office_telemetry.SAMPLE_SECONDS
        with reads() as later:
            assert (await c.get(url)).json()["now"] != first["now"]
        denied = await client(console_app(), signed_in=False).get(url)
    assert again["queries"] <= 1 < 10 < later["queries"]    # проверка входа своя у каждого запроса
    assert other_scope["queries"] > 10                      # другой состав карточек, другой снимок
    assert denied.status_code == 401
    office_telemetry.snapshots.clear()


async def test_office_rooms_never_share_a_snapshot(sqlite_db, monkeypatch):
    office_telemetry.snapshots.clear()
    data = AsyncMock(side_effect=lambda _db, room, *_a: {"room": room})
    monkeypatch.setattr(office_telemetry, "office_telemetry_data", data)
    for room in ("main", "other", "main"):
        monkeypatch.setattr(office_telemetry, "office_room", lambda room=room: room)
        assert await office_telemetry.office_telemetry("24h") == {"room": room}
    assert data.await_count == 2
    office_telemetry.snapshots.clear()


async def test_simultaneous_requests_share_one_calculation_and_a_failure_is_not_kept():
    store, calls = Snapshots(300), []

    async def build():
        calls.append(1)
        await asyncio.sleep(0)
        if len(calls) == 1:
            raise ConnectionError
        return len(calls)

    with pytest.raises(ConnectionError):
        await store.get("key", build)
    assert await asyncio.gather(*(store.get("key", build) for _ in range(5))) == [2] * 5


async def test_a_long_period_does_not_hold_up_another():
    store, month_ready = Snapshots(300), asyncio.Event()

    async def month():
        await month_ready.wait()
        return "30d"

    slow = asyncio.create_task(store.get("30d", month))
    await asyncio.sleep(0)                                  # расчёт за 30 дней уже идёт
    assert await asyncio.wait_for(store.get("24h", AsyncMock(return_value="24h")), 1) == "24h"
    assert not slow.done()
    month_ready.set()
    assert await slow == "30d"
