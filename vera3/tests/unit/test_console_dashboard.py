"""K3: дашборд — честные «Застряли» (1 ч), коннекторы N из M из /hub/status, лимиты исполнителей."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console import stuck
from dashboard.tasks_service import TaskItem
from hub_support import HUB_KEY, SECRET
from vera_shared.hub.repo_categories import save_category
from vera_shared.hub.repo_upstreams import save_upstream, set_health
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.room.attention import attention

NOW = datetime(2026, 12, 19, 12, 0)
HOUR = timedelta(hours=1)


def task(task_id="T-1", **kw) -> TaskItem:
    base = {"room": "main", "task_id": task_id, "title": "Задача", "status": "in_progress",
            "lease_holder": "claude", "lease_until": NOW - HOUR,
            "last_progress_at": NOW - timedelta(minutes=90), "last_progress_text": "шаг",
            "next_checkpoint_at": None, "waiting_until": None, "updated_at": NOW,
            "priority": 2, "depends_on": [], "recovery_hold": False, "pending_handoff_to": None}
    base.update(kw)
    r = SimpleNamespace(**base)
    return TaskItem(r, attention(r, NOW))


def with_attention(task_id="T-1", *, question=False, paused=False, **kw) -> TaskItem:
    item = task(task_id, **kw)
    att = attention(item.row, NOW, open_question_at=NOW - HOUR if question else None, paused=paused)
    return TaskItem(item.row, att)


def group_of(item: TaskItem, *others: TaskItem) -> str | None:
    return stuck.bucket(item, stuck.open_ids([item, *others]), NOW)


# --- честное «Застряли» ---------------------------------------------------------------------

def test_stuck_threshold_is_one_hour_for_every_card():
    old = with_attention(last_progress_at=NOW - timedelta(minutes=61))
    fresh = with_attention("T-2", last_progress_at=NOW - timedelta(minutes=59))
    urgent = with_attention("T-3", priority=0, last_progress_at=NOW - timedelta(minutes=61))
    calm = with_attention("T-4", priority=3, last_progress_at=NOW - timedelta(minutes=61))
    assert [group_of(i) for i in (old, fresh, urgent, calm)] == ["stuck", "fresh", "stuck", "stuck"]


def test_live_lease_needs_a_progress_check_without_joining_stuck():
    active = task(lease_until=NOW + HOUR)
    late = task("T-2", lease_until=NOW + HOUR, next_checkpoint_at=NOW - HOUR)
    expired = task("T-3", lease_until=NOW)
    counts, found = stuck.classify([active, late, expired], NOW)
    assert counts["progress"] == 2 and found == [expired]


def test_stuck_does_not_count_waiting_tasks():
    until = NOW + timedelta(hours=5)
    quiet = {"last_progress_at": NOW - timedelta(hours=9)}
    leased_wait = with_attention("T-1", lease_until=NOW + HOUR, waiting_until=until, **quiet)
    # без держателя attention говорит «никто не взял», но срок ожидания — законная причина
    free_wait = with_attention("T-2", waiting_until=until, lease_holder=None, lease_until=None,
                               status="open", updated_at=NOW - timedelta(hours=9), **quiet)
    asks = with_attention("T-3", question=True, **quiet)
    paused = with_attention("T-4", paused=True, **quiet)
    blocked = with_attention("T-5", status="blocked", **quiet)
    after = with_attention("T-6", depends_on=["T-7"], **quiet)
    dependency = with_attention("T-7", last_progress_at=NOW - timedelta(minutes=5))
    items = [leased_wait, free_wait, asks, paused, blocked, after, dependency]
    counts, found = stuck.classify(items, NOW)
    assert found == [] and counts["stuck"] == 0
    assert (counts["until"], counts["owner"], counts["paused"], counts["blocked"],
            counts["card"], counts["fresh"]) == (2, 1, 1, 1, 1, 1)


def test_lapsed_wait_and_closed_dependency_are_stuck_again():
    lapsed = with_attention("T-1", waiting_until=NOW - HOUR, last_progress_at=NOW - timedelta(hours=4))
    finished = with_attention("T-2", status="done", lease_holder=None, lease_until=None)
    after = with_attention("T-3", depends_on=["T-2"], last_progress_at=NOW - timedelta(hours=4))
    assert group_of(lapsed) == "stuck"
    assert group_of(after, finished) == "stuck"
    assert group_of(finished, after) is None


def test_released_card_counts_from_the_release_not_from_old_progress():
    released = with_attention(lease_holder=None, lease_until=None, status="open",
                              last_progress_at=NOW - timedelta(days=3),
                              updated_at=NOW - timedelta(minutes=5))
    forgotten = with_attention("T-2", lease_holder=None, lease_until=None, status="open",
                               last_progress_at=None, updated_at=NOW - timedelta(hours=2))
    assert (group_of(released), group_of(forgotten)) == ("fresh", "stuck")


def test_stuck_list_puts_the_longest_silent_first_and_groups_sum_to_open_cards():
    a = with_attention("A", last_progress_at=NOW - timedelta(hours=2))
    b = with_attention("B", last_progress_at=NOW - timedelta(hours=7))
    done = with_attention("C", status="done")
    counts, found = stuck.classify([a, b, done], NOW)
    assert [i.row.task_id for i in found] == ["B", "A"]
    assert sum(counts.values()) == 2


# --- эндпоинты: владелец, пустые и недостающие данные -------------------------------------------

@pytest.mark.asyncio
async def test_dashboard_endpoints_are_owner_only_and_read_only(sqlite_db):
    paths = ("/console/api/stuck", "/console/api/hub/status", "/console/api/overview")
    async with client(console_app(), signed_in=False) as c:
        anonymous = [(await c.get(p)).status_code for p in paths]
    async with client(console_app()) as c:
        owner = [(await c.get(p)).status_code for p in paths]
        write = await c.post("/console/api/stuck", json={})
    assert anonymous == [401, 401, 401] and owner == [200, 200, 200]
    assert write.status_code == 405, "дашборд только читает"


@pytest.mark.asyncio
async def test_dashboard_works_with_missing_data(sqlite_db):
    async with client(console_app()) as c:
        stuck_body = (await c.get("/console/api/stuck")).json()
        hub = (await c.get("/console/api/hub/status")).json()
        overview = (await c.get("/console/api/overview")).json()
    assert set(stuck_body["areas"]) == {"all", "work", "personal"}
    for area in stuck_body["areas"].values():
        assert (area["count"], area["items"]) == (0, [])
        assert sum(g["count"] for g in area["groups"]) == 0
    assert (hub["ok"], hub["total"], hub["categories"]) == (0, 0, [])
    assert overview["registrations"] == [] and overview["executors"] == []


@pytest.mark.asyncio
async def test_connector_errors_carry_no_secrets_or_provider_text(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    await save_category("memory", "Память", 10)
    good = await save_upstream(UpstreamSpec("vera", "memory", url="http://mcp:8000/mcp",
                                            category_id="memory"))
    leaks = {"timeout": f"rpc: token https://u:p@crm.example/mcp?key={SECRET} rejected 403",
             "down": f"down: upstream unreachable: ConnectError https://x.example/?t={SECRET}",
             "down503": f"down: upstream HTTP 503 {SECRET}"}
    ids = [await save_upstream(UpstreamSpec("sniffer", name, url=f"https://c.example/{SECRET}",
                                            category_id="memory")) for name in leaks]
    await set_health(good, "ok", "", 5, 10)
    for upstream_id, text in zip(ids, leaks.values(), strict=True):
        await set_health(upstream_id, "down", text)
    async with client(console_app()) as c:
        response = await c.get("/console/api/hub/status")
    body = response.json()
    assert (body["ok"], body["total"]) == (1, 4)
    dump = response.text
    for banned in (SECRET, "crm.example", "x.example", "c.example", "ConnectError", "@", "http://",
                   "https://"):
        assert banned not in dump, banned
    errors = {c["id"]: c["error"] for g in body["categories"] for c in g["connectors"]}
    assert errors["sniffer/down503"] == "недоступен (HTTP 503)"


@pytest.mark.asyncio
async def test_stuck_endpoint_end_to_end_from_real_cards(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as c:
        body = (await c.get("/console/api/stuck")).json()
    area = body["areas"]["all"]
    groups = {g["key"]: g["count"] for g in area["groups"]}
    # T-held держит аренду и ждёт ответа владельца — «ждёт владельца», а не «застряла»;
    # T-free только что отпустили — свежая
    assert groups["owner"] == 1 and groups["fresh"] == 1
    assert area["count"] == groups["stuck"] == 0 and body["after_s"] == 3600


@pytest.mark.asyncio
async def test_stuck_endpoint_lists_a_silent_card_and_not_a_waiting_one(sqlite_db):
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks
    from vera_shared.timeutil import utc_naive_now
    for name in ("T-silent", "T-waiting"):
        held = await tasks.claim(room="main", task_id=name, agent="claude", lease_seconds=3600,
                                 session="s-1", title=name)
        assert held["fencing_token"]
    long_ago = utc_naive_now() - timedelta(hours=3)
    async with get_session() as s:
        for name, until in (("T-silent", None), ("T-waiting", utc_naive_now() + timedelta(hours=4))):
            card = await s.get(RoomTaskRow, ("main", name))
            card.last_progress_at, card.waiting_until = long_ago, until
            if name == "T-silent":
                card.lease_until = long_ago
        await s.commit()
    async with client(console_app()) as c:
        body = (await c.get("/console/api/stuck")).json()
    area = body["areas"]["all"]
    assert [i["task_id"] for i in area["items"]] == ["T-silent"] and area["count"] == 1
    assert {g["key"]: g["count"] for g in area["groups"]}["until"] == 1


@pytest.mark.asyncio
async def test_stuck_counts_are_exact_per_area_beyond_the_list_limit(sqlite_db):
    from dashboard.console.stuck_view import LIST_LIMIT
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks
    from vera_shared.timeutil import utc_naive_now
    personal, work = LIST_LIMIT + 5, LIST_LIMIT + 2
    names = [(f"P-{n}", None) for n in range(personal)] + [
        (f"W-{n}", ["D:/Projects/SintOS/api"]) for n in range(work)]
    for name, paths in names:
        await tasks.claim(room="main", task_id=name, agent="codex", lease_seconds=36000,
                          session="s-9", title=name, paths=paths)
    long_ago = utc_naive_now() - timedelta(hours=3)
    async with get_session() as s:
        for name, _ in names:
            card = await s.get(RoomTaskRow, ("main", name))
            card.last_progress_at = card.lease_until = long_ago
        await s.commit()
    async with client(console_app()) as c:
        body = (await c.get("/console/api/stuck")).json()["areas"]
    assert [body[a]["count"] for a in ("all", "work", "personal")] == [personal + work, work, personal]
    # список обрезан, но обрезка идёт после фильтра области: «Работа» не пуста из-за чужих карточек
    assert [len(body[a]["items"]) for a in ("all", "work", "personal")] == [LIST_LIMIT] * 3
    assert {i["area"] for i in body["work"]["items"]} == {"work"}
    assert {i["area"] for i in body["personal"]["items"]} == {"personal"}
    for area in body.values():
        assert sum(g["count"] for g in area["groups"]) == area["count"]
