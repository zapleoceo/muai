"""The PM is a durable prerequisite, not a Room placeholder."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console import office_pm as pm
from dashboard.console import pm_brief, pm_brief_role, studio_tasks
from dashboard.console.department import store
from dashboard.console.studio_team import state as st
from office_pm_helpers import pm_test_route, pm_turn, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery, delivery_issue, selection
from vera_shared.office.request_terms import terms
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def submit(ch="a"):
    return await studio_tasks.create_office_task(studio_tasks.NewTask(
        title="Исправить пульт", goal="Проверить на телефоне", project="Vera", client_id=ch * 32))


@pytest.mark.parametrize("legacy", [False, True])
async def test_pm_rollback_then_reuse_brief_and_both_receipts(sqlite_db, monkeypatch, legacy):
    broker = subscription(monkeypatch)
    await add(sqlite_db, here("Acer_Panel"))
    put = st.put

    async def fail_source_receipt(kind, key, body):
        if kind == repo.RECEIPT:
            raise RuntimeError("source receipt")
        return await put(kind, key, body)

    with monkeypatch.context() as m:
        m.setattr(st, "put", fail_source_receipt)
        with pytest.raises(RuntimeError, match="source receipt"):
            await submit()
    assert not await st.rows(pm.KIND)
    assert not await st.rows("office_pm_goal")
    assert not await st.find(repo.RECEIPT, "studio-" + "a" * 32)

    result = await submit()
    key = result["task_id"]
    assert result["preparing"] and (await submit("b"))["task_id"] == key
    assert (await studio_tasks.preparations())["items"][0]["status"] == "queued"
    pending = await st.require(pm.KIND, key)
    assert pending["department_owner"] == "pm"
    if legacy:
        await st.put(pm.KIND, key, {k: v for k, v in pending.items() if k != "department_owner"})
    with monkeypatch.context() as m:
        m.setattr(pm.delivery_issue, "issue", AsyncMock(side_effect=RuntimeError("delivery")))
        await pm_turn()
    retry = await st.require(pm.KIND, key)
    assert retry["state"] == "retry" and retry["department_owner"] == "pm"
    event = await store.require(retry["engine"])
    assert await pm_brief_role._live(event) == retry
    for wrong in ({"role": "qa"}, {"agent": "qa"}, {"source": "studio"}, {"kind": "question"},
                  {"data": {"payload": {"task_id": "another-task"}}}):
        assert await pm_brief_role._live({**event, **wrong}) is None
    async with sqlite_db() as db:
        assert not await db.scalar(select(pm.Task))
        assert not await db.scalar(select(RoomTaskEventRow))
    await pm_turn()
    assert (await st.require(pm.KIND, key))["department_owner"] == "pm"
    assert broker.await_count == 1
    kw = broker.await_args.kwargs
    assert kw["queue"] == "agent.office.pm" and kw["no_paid"] is True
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


async def test_preparation_panel_shows_when_pm_does_not_take_new_work(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch)
    key = (await submit())["task_id"]
    expected = "ТЗ ждёт, пока PM снова будет брать новые поручения"
    assert (await studio_tasks.preparations())["items"][0]["reason"] != expected
    for mode in ("off", "drain"):
        monkeypatch.setenv("PM_ENGINE", mode)
        await pm_turn()
        assert (await studio_tasks.preparations())["items"][0]["reason"] == expected
    row = await st.require(pm.KIND, key)
    assert row["state"] == "queued" and row["reason"] != expected and not broker.await_count
    await st.put(pm.KIND, key, {**row, "engine": "existing"})
    assert (await studio_tasks.preparations())["items"][0]["reason"] != expected


async def test_external_signal_is_done_with_the_terms(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    key = await pm.enqueue(task_id="vera-inbox-3", project="Vera", title="Пульт", goal="Оценить", event_id=3)
    await pm_turn()
    assert not await pm.preparing(key)
    assert (await st.require(pm.KIND, key))["stage"] == pm.CHOOSING
    async with sqlite_db() as db:
        task = (await db.scalars(select(pm.Task))).one()
        assert terms(owner=False) in task.next_action
        assert "qa_required" in await db.scalars(select(RoomTaskEventRow.kind))


@pytest.mark.parametrize("title", ["Не работает отчёт", "Добавить выгрузку", "development", "Баг", "Не хватает функции"])
async def test_required(title):
    assert await pm.required("Office", title, "Проверить результат")


async def test_late_pm_delivery_commits_issue_once_and_only_updates_current_receipts(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    routes = AsyncMock(return_value={})
    monkeypatch.setattr(selection, "pm_routes", routes)
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    key = (await submit())["task_id"]
    assert (await submit("b"))["task_id"] == key
    await pm_turn()
    ready = await st.require(pm.KIND, key)
    assert ready["stage"] == pm.CHOOSING
    # A superseded source and a source since rebound to another card must not be overwritten.
    stale = "studio-" + "b" * 32
    await st.put(repo.RECEIPT, stale, {"task_id": key, "reason": "Позднее решение", "pm_preparing": False})
    foreign = "foreign"
    await st.put(repo.RECEIPT, foreign, {"task_id": "other", "reason": ready["reason"]})
    await st.put(pm.KIND, key, {**ready, "sources": [*ready["sources"], foreign]})
    now = utc_naive_now()
    await add(sqlite_db, Item(kind=jobs.DELIVERY, id=key, body={
        "room": "main", "task": key, "state": "queued", "at": jobs.stamp(now)}))

    async def advance(at):
        async with sqlite_db() as db:
            card = await db.get(pm.Task, ("main", key))
            ticket = await db.get(Item, (jobs.DELIVERY, key))
            await delivery._advance(db, ticket, card, at, server_dispatcher=True)
            return ticket.body["state"]

    assert await advance(now) == "waiting_model"
    async with sqlite_db() as db:
        route = await pm_test_route(db, "Panel")
    routes.return_value = {"Panel": route}
    why = selection.route_reason(route)
    with monkeypatch.context() as m:
        m.setattr(delivery_issue, "issue", AsyncMock(side_effect=RuntimeError("delivery failed")))
        with pytest.raises(RuntimeError, match="delivery failed"):
            await advance(now + timedelta(seconds=20))
    assert (await st.require(pm.KIND, key))["stage"] == pm.CHOOSING
    assert (await st.require(repo.RECEIPT, key))["reason"] == ready["reason"]

    assert await advance(now + timedelta(seconds=21)) == "sent"
    issued = await st.require(pm.KIND, key)
    current = await st.require(repo.RECEIPT, key)
    assert issued["stage"] == pm.ISSUED and issued["reason"] == pm.ISSUED + " · " + why
    assert current["reason"] == "Прямое поручение · ТЗ готово" and not current["pm_preparing"]
    assert (await st.require(repo.RECEIPT, stale))["reason"] == "Позднее решение"
    assert (await st.require(repo.RECEIPT, foreign))["task_id"] == "other"
    assert (await st.require(repo.RECEIPT, foreign))["reason"] == ready["reason"]

    assert await advance(now + timedelta(seconds=22)) == "sent"
    assert await st.require(pm.KIND, key) == issued
    assert await st.require(repo.RECEIPT, key) == current
    assert broker.await_count == 1
    async with sqlite_db() as db:
        assert len(list(await db.scalars(select(RoomMessageRow)))) == 1
        events = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.text == why)))
        assert len(events) == 1 and events[0].data["executor_model"] == route.model
