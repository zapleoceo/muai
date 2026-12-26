"""The PM is a durable prerequisite, not a Room placeholder."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console import office_pm as pm
from dashboard.console import pm_brief, studio_tasks
from dashboard.console.inbox import repo
from dashboard.console.studio_team import state as st
from office_pm_helpers import pm_turn, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow
from vera_shared.office.request_terms import terms

pytestmark = pytest.mark.asyncio


async def submit(ch="a"):
    return await studio_tasks.create_office_task(studio_tasks.NewTask(
        title="Исправить пульт", goal="Проверить на телефоне", project="Vera", client_id=ch * 32))


async def test_pm_rollback_then_reuse_brief_and_both_receipts(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch)
    await add(sqlite_db, here("Acer_Panel"))
    result = await submit()
    key = result["task_id"]
    assert result["preparing"] and (await submit("b"))["task_id"] == key
    assert (await studio_tasks.preparations())["items"][0]["status"] == "queued"
    with monkeypatch.context() as m:
        m.setattr(pm.delivery, "issue", AsyncMock(side_effect=RuntimeError("delivery")))
        await pm_turn()
    assert (await st.require(pm.KIND, key))["state"] == "retry"
    async with sqlite_db() as db:
        assert not await db.scalar(select(pm.Task))
        assert not await db.scalar(select(RoomTaskEventRow))
    await pm_turn()
    assert broker.await_count == 1
    kw = broker.await_args.kwargs
    assert kw["queue"] == "agent.office.pm"
    assert not {"model", "free_only", "capability", "tools"} & kw.keys()
    assert "Проект и агент" in kw["messages"][0]["content"]
    assert not (await studio_tasks.preparations())["items"]
    assert not (await submit("c"))["preparing"]
    for ch in "ab":
        assert not (await st.require(repo.RECEIPT, "studio-" + ch * 32))["pm_preparing"]
    async with sqlite_db() as db:
        card = (await db.scalars(select(pm.Task))).one()
        assert card.responsible == "Acer_Panel" and all(k in card.next_action for k in pm_brief.FIELDS)
        assert "qa_required" in await db.scalars(select(RoomTaskEventRow.kind))
        assert (await db.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "request"))).one()


async def test_a_switched_off_pm_is_seen_on_the_screen(sqlite_db, monkeypatch):
    async def reason():
        return (await studio_tasks.preparations())["items"][0]["reason"]

    subscription(monkeypatch)
    key = (await submit())["task_id"]
    assert "выключен" not in await reason()
    for mode in ("off", "drain"):
        monkeypatch.setenv("PM_ENGINE", mode)
        await pm_turn()
        assert await reason() == "PM выключен, ТЗ ждёт в очереди"
    row = await st.require(pm.KIND, key)
    assert row["state"] == "queued" and "выключен" not in row["reason"]
    await st.put(pm.KIND, key, {**row, "engine": "e"})  # drain finishes what the role has
    assert "выключен" not in await reason()
    monkeypatch.setenv("PM_ENGINE", "off")
    assert "выключен" in await reason()


async def test_external_signal_is_done_with_the_terms(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    key = await pm.enqueue(task_id="vera-inbox-3", project="Vera", title="Пульт", goal="Оценить", event_id=3)
    await pm_turn()
    assert await pm.preparing(key)
    await add(sqlite_db, here("Acer_Panel"))
    await pm_turn()
    async with sqlite_db() as db:
        task = (await db.scalars(select(pm.Task))).one()
        assert terms(owner=False) in task.next_action
        assert "qa_required" in await db.scalars(select(RoomTaskEventRow.kind))


@pytest.mark.parametrize("title", ["Не работает отчёт", "Добавить выгрузку", "development", "Баг", "Не хватает функции"])
async def test_required(title):
    assert await pm.required("Office", title, "Проверить результат")
