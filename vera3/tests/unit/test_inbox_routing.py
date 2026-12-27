"""Единая очередь проверяется на локальных событиях, без сетевых каналов."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from dashboard.console import studio_tasks
from dashboard.console.inbox import feed
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from office_pm_helpers import pm_turn, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.delivery import selection
from vera_shared.office import fitness
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def here(name, agent="dot", minutes=1):
    return Message(room="main", message_id="here-" + name, from_session=name, from_agent=agent,
                   body="here", created_at=utc_naive_now() - timedelta(minutes=minutes))


async def test_profile_project_load_freshness_and_trusted_sender(sqlite_db):
    await add(sqlite_db, here("Acer_Vera"), here("Acer_Panel"), here("Acer_SIM", minutes=16),
              here("Acer_Office", agent="unknown"), here("Acer_AIbroker"), here("Acer_Inbox"))
    assert (await selection.select_executor("Vera", "tech", "Обновить пульт"))[0] == "Acer_Panel"
    assert (await selection.select_executor("AIbroker", "tech", "Проверить очередь"))[0] == "Acer_AIbroker"
    assert (await selection.select_executor("Office", "finance", ""))[0] == "Acer_Inbox"
    for project in ("Office", "SIM"):
        assert (await selection.select_executor(project, "tech", "Проверить сборку"))[0] == selection.PM
    await add(sqlite_db, Task(room="main", task_id="busy", created_by="test", status="in_progress",
                              holder_session="Acer_Panel", lease_holder="dot",
                              lease_until=utc_naive_now() + timedelta(minutes=1)))
    assert (await selection.select_executor("Vera", "tech", "Пульт"))[0] == "Acer_Vera"
    assert selection.project_for("other", "Исправить AIbroker") == "AIbroker"
    assert fitness.direct_role("Подготовить ответ") == "reply"
    assert fitness.direct_role("Сверить оплату") == "finance"
    assert fitness.direct_role("Сравнить результаты") == "research"


async def test_direct_repeat_real_claim_and_close(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    await add(sqlite_db, here("Acer_Panel"))
    data = {"title": "Исправить пульт", "goal": "Проверить на телефоне", "project": "Vera", "priority": 2}
    a, b = await asyncio.gather(*(studio_tasks.create_office_task(
        studio_tasks.NewTask(**data, client_id=ch * 32)) for ch in "ab"))
    assert a["task_id"] == b["task_id"] and a["created"] != b["created"]

    await pm_turn()

    async def view():
        [item] = (await feed.inbox("office", "", "", ""))["items"]
        assert "Прямое поручение" in item["reason"]
        return item["task"]

    initial = await view()
    assert initial["responsible"] == "Acer_Panel" and initial["holder"] is None
    assert initial["state"] == "unassigned"
    async with sqlite_db() as db:
        request = (await db.scalars(select(Message).where(Message.status == "request"))).one()
        assert request.task_id == a["task_id"] and request.to_agent == "dot"
        card = (await db.scalars(select(Task))).one()
        card.status, card.lease_holder, card.holder_session = "in_progress", "dot", "Acer_Panel"
        card.lease_until = utc_naive_now() + timedelta(minutes=5)
        card.last_progress_at = utc_naive_now()
    current = await view()
    assert current["state"] == "in_progress" and current["holder"] == "Acer_Panel" and current["progress_at"]
    async with sqlite_db() as db:
        card = (await db.scalars(select(Task))).one()
        card.status, card.lease_holder, card.lease_until = "done", None, None
    assert (await view())["state"] == "done"
    for ch in "ab":
        replay = await studio_tasks.create_office_task(studio_tasks.NewTask(**data, client_id=ch * 32))
        assert not replay["created"] and replay["task_id"] == a["task_id"]


@pytest.mark.parametrize("project", ["SinOS", "sintegrum", "ITSTEP"])
async def test_manual_it_step_task_is_refused_without_card(sqlite_db, project):
    with pytest.raises(HTTPException) as refused:
        await studio_tasks.create_office_task(studio_tasks.NewTask(
            title="Отчёт", goal="Собрать", project=project, client_id="d" * 32))
    assert refused.value.status_code == 409 and "только в Jira" in refused.value.detail
    async with sqlite_db() as db:
        assert not (await db.scalars(select(Task))).all()
    assert not await st.find(repo.RECEIPT, "studio-" + "d" * 32)


async def test_manual_task_allows_work_mentions(sqlite_db):
    result = await studio_tasks.create_office_task(studio_tasks.NewTask(
        title="Обновить отчёт", goal="Перенести IT STEP", project="Vera", client_id="c" * 32))
    assert result["created"]
    async with sqlite_db() as db:
        card = (await db.scalars(select(Task))).one()
        assert card.project == "Vera" and card.next_action == "Перенести IT STEP"
