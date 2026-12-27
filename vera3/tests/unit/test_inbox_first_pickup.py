"""An inbound task must use the same audience on its first delivery and later retries."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console import office_pm
from dashboard.console.inbox import dispatch
from dashboard.console.studio_team import state as st
from office_pm_helpers import pm_turn, quota, subscription
from sqlalchemy import select
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from test_inbox_routing import here
from test_pm_access_delivery import _grant
from test_pm_complexity import SONNET, _profile
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.office import pm_reach
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("project", ["personal", "family", "vera"])
@pytest.mark.parametrize("fast", [True, False])
async def test_protected_first_pickup(sqlite_db, project, fast):
    await configure()
    await add(sqlite_db, event(1, project=project), here("Acer_Inbox"), here("DOT", "codex"))
    if project == "vera":
        await add(sqlite_db, _grant(1, "other"))
    if fast:
        await rapid.process_event(await lease(1), agent=AsyncMock(return_value={"route": "reply"}))
    else:
        await dispatch.enqueue(1, "reply", automatic=True, executor="dot")
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["task_id"] == "vera-inbox-1" and "delivery_ms" not in receipt
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", "vera-inbox-1"))
        assert task.responsible == SERVER_DISPATCHER and task.auto_pickup
        assert not task.lease_holder and task.next_checkpoint_at is None
        assert not await db.scalar(select(RoomMessageRow).where(RoomMessageRow.task_id == task.task_id))


@pytest.mark.parametrize("project", ["personal", "family"])
async def test_private_pm_brief_waits_for_a_listening_recipient(sqlite_db, monkeypatch, project):
    subscription(monkeypatch, registered=False)
    await add(sqlite_db, _profile("DOT", SONNET, "codex"), here("DOT", "codex"))
    key = await office_pm.enqueue(task_id="vera-inbox-1", project=project, title="Оценка", goal="Проверка",
                                  event_id=1, trusted=False)
    await pm_turn()
    job = await st.find(office_pm.KIND, key)
    assert job["state"] == "ready" and job["stage"] == office_pm.CHOOSING and job.get("brief")
    assert not job.get("executor_principal") and not job.get("executor_model")
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        assert task.personal and task.status == "open" and task.responsible == SERVER_DISPATCHER
        assert not task.lease_holder and task.next_checkpoint_at is None
        assert not await db.scalar(select(RoomMessageRow).where(RoomMessageRow.task_id == key))


@pytest.mark.parametrize("project", ["family", "vera"])
async def test_first_pm_delivery(sqlite_db, monkeypatch, project):
    subscription(monkeypatch, registered=False)
    await add(sqlite_db, _profile("DOT", SONNET, "codex"))
    await add(sqlite_db, quota("DOT", "codex"))
    if project == "vera":
        await add(sqlite_db, _grant(1, "other"), here("DOT", "codex"))
    else:
        listeners = AsyncMock(return_value={("DOT", "codex"): utc_naive_now()})
        monkeypatch.setattr(pm_reach, "listeners", listeners)
    key = await office_pm.enqueue(task_id="vera-inbox-1", project=project, title="Оценка", goal="Проверка",
                                  event_id=1, trusted=False)
    await pm_turn()
    job = await st.find(office_pm.KIND, key)
    assert job["state"] == "ready" and not job["access_required"] and not job["trusted"]
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        assert task.responsible == "DOT" and task.next_checkpoint_at
        request = (await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == key))).one()
        assert request.to_agent == "codex"
