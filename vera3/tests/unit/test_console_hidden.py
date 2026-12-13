"""Скрытые проекты: пропадают из очереди, счётчиков и исполнителей пульта, история остаётся."""
from __future__ import annotations

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console.hidden import HIDDEN_ENV, hidden_projects, is_hidden
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks


def test_matching_by_project_name_and_task_prefix(monkeypatch):
    monkeypatch.setenv(HIDDEN_ENV, " SINOS , it-step ")
    hidden = hidden_projects()
    assert is_hidden("SinOS", "T-1", hidden) and is_hidden("IT STEP", "T-2", hidden)
    assert is_hidden(None, "SINOS-42", hidden) and is_hidden(None, "sinos-7", hidden)
    assert not is_hidden("SintOS", "T-3", hidden) and not is_hidden("Vera", "SINO-1", hidden)
    assert not is_hidden("Vera", "T-4", frozenset())


def test_the_compose_default_covers_every_sinos_alias(monkeypatch):
    monkeypatch.setenv(HIDDEN_ENV, "SINOS,SINTOS,Sintegrum OS")
    hidden = hidden_projects()
    for project in ("SINOS", "SinOS", "SintOS", "sintos", "Sintegrum OS", "sintegrum-os"):
        assert is_hidden(project, "T-1", hidden), project
    for task_id in ("SINOS-323", "SINTOS-7"):
        assert is_hidden(None, task_id, hidden), task_id
    # только проект и префикс task_id: упоминание в заголовке задачу не скрывает
    assert not is_hidden("Vera", "T-2", hidden) and not is_hidden("Sintegrum", "T-3", hidden)


def test_nothing_hidden_by_default(monkeypatch):
    monkeypatch.delenv(HIDDEN_ENV, raising=False)
    assert hidden_projects() == frozenset()


@pytest.mark.asyncio
async def test_hidden_tasks_leave_the_queue_counts_and_executors_but_stay_in_the_db(
        sqlite_db, monkeypatch):
    await seed_tasks()
    await tasks.claim(room="main", task_id="SINOS-1", agent="codex", lease_seconds=900,
                      title="Задача SinOS")
    await tasks.claim(room="main", task_id="T-sin", agent="codex", lease_seconds=900,
                      title="Ещё SinOS")
    async with get_session() as s:
        (await s.get(RoomTaskRow, ("main", "T-sin"))).project = "SINOS"
        await s.commit()
    monkeypatch.setenv(HIDDEN_ENV, "SINOS")
    async with client(console_app()) as c:
        work = (await c.get("/console/api/queue?tab=work")).json()
        overview = (await c.get("/console/api/overview")).json()
    ids = {i["task_id"] for i in work["items"]}
    assert "SINOS-1" not in ids and "T-sin" not in ids
    assert work["counts"]["work"] == len(work["items"])
    held = [t["task_id"] for e in overview["executors"] for t in e["tasks"]]
    assert "SINOS-1" not in held and "T-sin" not in held
    async with get_session() as s:
        kept = (await s.execute(select(RoomTaskRow.task_id)
                                .where(RoomTaskRow.task_id.in_(["SINOS-1", "T-sin"])))).scalars().all()
    assert sorted(kept) == ["SINOS-1", "T-sin"]
