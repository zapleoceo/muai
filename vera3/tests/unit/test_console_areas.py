"""Работа или личное: правило по проекту, ссылкам и путям, env-переопределение и фильтр API."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console.areas import (
    PERSONAL,
    WORK,
    WORK_HOSTS_ENV,
    WORK_PROJECTS_ENV,
    area_of,
    load_rules,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks


def row(project: str | None = None, refs: list[Any] | None = None,
        paths: list[Any] | None = None, task_id: str = "T-1") -> RoomTaskRow:
    return RoomTaskRow(room="main", task_id=task_id, project=project,
                       refs=refs or [], paths=paths or [])


def area(**fields: Any) -> str:
    return area_of(row(**fields), load_rules())


@pytest.fixture(autouse=True)
def default_lists(monkeypatch):
    monkeypatch.delenv(WORK_PROJECTS_ENV, raising=False)
    monkeypatch.delenv(WORK_HOSTS_ENV, raising=False)


def ref(url: str) -> dict[str, str]:
    return {"kind": "url", "ref": url, "excerpt": ""}


@pytest.mark.parametrize("url", [
    "https://gitlab.itstep.org/sintos/api/-/merge_requests/12",
    "git@gitlab.com:team/repo.git",
    "https://user@gitlab.example.net/a/b",
    "gitlab.itstep.org/group/repo",
])
def test_gitlab_ref_is_work(url):
    assert area(refs=[ref(url)]) == WORK


@pytest.mark.parametrize("project", ["SintOS", "sintos", "SINOS", "SinOS", "Sintegrum", "sinregrum", "LAMAS",
                                     "IT STEP", "it-step", "ItStep", "Stepan2"])
def test_work_project_name_is_work(project):
    assert area(project=project) == WORK


@pytest.mark.parametrize("fields", [
    {"project": "Vera", "refs": [ref("https://github.com/zapleoceo/muai/pull/159")]},
    {"project": "AIbroker"},
    {"project": "Veranda", "paths": ["vera3/services/dashboard/src"]},
    {"project": None},
    {"project": "SIM", "paths": ["src/step/run.py", "D:/Projects/sin/x"]},
    {"refs": [ref("https://mygitlab.io/x"), "not a url", 42]},
    {"refs": [ref("https://itstep.org.example/a"), ref("https://evil-itstep.org/x")]},
    {"refs": [ref("https://jira.itstep.atlassian.net.evil.com/b"), ref("https://notgitlab.com/c")]},
    {"paths": ["D:/Projects/itstep.org.example/x"]},
])
def test_github_and_everything_else_is_personal(fields):
    assert area(**fields) == PERSONAL


def test_paths_into_a_work_repo_or_gitlab_are_work():
    assert area(paths=["D:/Projects/SintOS/backend/app.py"]) == WORK
    assert area(paths=["C:\\work\\Lamas\\main.go"]) == WORK
    assert area(paths=["https://gitlab.itstep.org/x/y/-/blob/main/a.py"]) == WORK


def test_task_id_prefix_is_work():
    assert area(task_id="SIN-42") == WORK
    assert area(task_id="SINOS-7") == WORK
    assert area(task_id="step-7") == WORK


@pytest.mark.parametrize("url", [
    "https://itstep.org/x", "https://lms.itstep.org/y", "https://itstep.atlassian.net/browse/S-1",
])
def test_known_corporate_domains_and_their_subdomains_are_work(url):
    assert area(refs=[ref(url)]) == WORK


def test_env_overrides_both_lists(monkeypatch):
    monkeypatch.setenv(WORK_PROJECTS_ENV, "Orchestra, Acme ")
    monkeypatch.setenv(WORK_HOSTS_ENV, "git.acme.io")
    assert area(project="orchestra") == WORK
    assert area(project="SintOS") == PERSONAL
    assert area(refs=[ref("https://git.acme.io/a/b")]) == WORK
    assert area(refs=[ref("https://gitlab.itstep.org/a/b")]) == PERSONAL


def test_blank_env_keeps_defaults(monkeypatch):
    monkeypatch.setenv(WORK_PROJECTS_ENV, "  ")
    assert area(project="SintOS") == WORK


@pytest.mark.asyncio
async def test_queue_carries_area_and_filters_by_it(sqlite_db):
    await seed_tasks()
    await tasks.claim(room="main", task_id="T-work", agent="codex", lease_seconds=60,
                      title="Рабочая", paths=["https://gitlab.itstep.org/sintos/api"])
    await tasks.release(room="main", task_id="T-work", agent="codex", fencing_token=1,
                        status="open")
    async with client(console_app()) as c:
        every = (await c.get("/console/api/queue?tab=work")).json()
        work = (await c.get("/console/api/queue?tab=work&area=work")).json()
        mine = (await c.get("/console/api/queue?tab=me&area=personal")).json()
        none = (await c.get("/console/api/queue?tab=me&area=work")).json()
        bad = await c.get("/console/api/queue?area=office")
    assert {i["task_id"]: i["area"] for i in every["items"]} == {
        "T-free": PERSONAL, "T-work": WORK}
    assert [i["task_id"] for i in work["items"]] == ["T-work"]
    assert work["counts"] == {"work": 1, "me": 0, "done": 0}
    assert [i["task_id"] for i in mine["items"]] == ["T-held"]
    assert none["items"] == [] and bad.status_code == 422


async def _closed(task_id: str, **fields: Any) -> None:
    await tasks.claim(room="main", task_id=task_id, agent="codex", lease_seconds=60,
                      title=task_id, **fields)
    await tasks.release(room="main", task_id=task_id, agent="codex", fencing_token=1,
                        status="done")


@pytest.mark.asyncio
async def test_closed_today_is_counted_per_area_before_the_done_list_is_cut(sqlite_db,
                                                                            monkeypatch):
    from dashboard.console import queue_view

    monkeypatch.setattr(queue_view, "DONE_LIMIT", 2)
    for n in range(3):
        await _closed(f"P-{n}")
    for n in range(2):
        await _closed(f"W-{n}", paths=["D:/Projects/SintOS/api"])
    async with client(console_app()) as c:
        done = (await c.get("/console/api/queue?tab=done")).json()
        work = (await c.get("/console/api/queue?tab=done&area=work")).json()
    assert len(done["items"]) == 2 and done["counts"]["done"] == 5
    assert done["done_day"] == {"all": 5, "work": 2, "personal": 3}
    assert all(item["closed_24h"] for item in done["items"])
    assert work["done_day"]["work"] == 2



def test_closed_24h_needs_state_done_within_the_last_24_hours():
    from dashboard.console import queue_view
    from vera_shared.room.attention import CANCELLED, DONE

    now = datetime(2026, 12, 13, 12, 0)

    def item(state: str, hours: float | None) -> Any:
        since = None if hours is None else now - timedelta(hours=hours)
        return SimpleNamespace(attention=SimpleNamespace(state=state, since=since))

    assert queue_view.is_closed_24h(item(DONE, 1), now)
    assert queue_view.is_closed_24h(item(DONE, 24), now)
    assert not queue_view.is_closed_24h(item(DONE, 24.1), now)
    assert not queue_view.is_closed_24h(item(CANCELLED, 1), now)
    assert not queue_view.is_closed_24h(item(DONE, None), now)
