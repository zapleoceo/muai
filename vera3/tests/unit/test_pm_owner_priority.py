"""Priority is independent from technical complexity and untrusted message contents."""
import pytest
from dashboard.console import office_pm, studio_tasks
from dashboard.console.inbox.routing_gate import pm_task
from dashboard.console.studio_team import state as st


@pytest.mark.asyncio
@pytest.mark.parametrize(("title", "priority", "expected"), [
    ("Задача срочная! Исправить пульт", 2, 0),
    ("Исправить пульт", 0, 0),
    ("Не срочно исправить пульт", 2, 2),
    ("Срочно исправить пульт", 3, 3),
])
async def test_owner_priority(sqlite_db, title, priority, expected):
    result = await studio_tasks.create_office_task(studio_tasks.NewTask(
        title=title, goal="Исправить пульт", project="Vera", client_id="e"*32, priority=priority))
    row = await st.require(office_pm.KIND, result["task_id"])
    assert row["priority"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "expected"), [(None, 1), ("Не срочно", 1), ("Срочно, пожалуйста", 0)])
async def test_only_owner_reply_can_promote_external_urgent_subject(sqlite_db, answer, expected):
    key = await pm_task(810, "Vera", "tech", "Срочно исправить пульт", 1, answer)
    row = await st.require(office_pm.KIND, key)
    assert row["priority"] == expected and row["trusted"] is False
