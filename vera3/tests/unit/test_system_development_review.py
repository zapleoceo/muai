"""The development department starts review without a connected desktop reviewer."""
import pytest
from dashboard.console import pm_brief
from sqlalchemy import select
from test_office_qa import HELD, KEY, SHA
from test_pm_complexity import SIMPLE
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room import qa_queue, qa_submit, tasks


@pytest.mark.parametrize("project", ["muai", "Vera", "AIbroker", "sniffer"])
@pytest.mark.parametrize(("level", "model"), [("simple", "terra"), ("standard", "sol")])
def test_system_review_keeps_the_recommended_class(project, level, model):
    row = {"trusted": True, "title": "Пульт", "goal": "Поменять цвет иконки", "project": project}
    result = pm_brief.decision(row, dict(SIMPLE, complexity=level, model=model))
    assert result["qa_required"] and result["complexity"] == level


@pytest.mark.asyncio
async def test_holder_can_start_review_without_pm(sqlite_db):
    await tasks.open_task(**KEY, title="Fix", project="muai", agent="dot", paths=None)
    await tasks.claim(**KEY, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "qa-test"))
        row.refs = [{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/12"}]
    with pytest.raises(tasks.TaskBusy, match="room_task_qa_submit"):
        await tasks.release(**HELD, status="done", note="готово")
    with pytest.raises(ValueError, match="Репозиторий"):
        await qa_submit.submit(**HELD, repo="sniffer", pr=12, sha=SHA)
    for _ in range(2):
        result = await qa_submit.submit(**HELD, repo="muai", pr=12, sha=SHA)
        assert result["status"] == "qa_submitted"
    async with sqlite_db() as db:
        events = await db.scalars(select(Event.kind).where(Event.kind.like("qa_%")).order_by(Event.id))
        assert list(events) == ["qa_required", "qa_submitted"]
    assert await qa_queue.pending("main")
    with pytest.raises(tasks.TaskBusy):
        await tasks.release(**HELD, status="done", note="готово")


@pytest.mark.asyncio
@pytest.mark.parametrize(("project", "repo"), [("Veranda", "veranda_my"), ("Vera", "muai")])
async def test_no_implicit_review_for_record_only_or_personal(sqlite_db, project, repo):
    await tasks.open_task(**KEY, title="Note", project=project, agent="dot", paths=None)
    await tasks.claim(**KEY, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "qa-test"))
        row.personal = project == "Vera"
    result = await qa_submit.submit(**HELD, repo=repo, pr=12, sha=SHA)
    assert result["status"] == "qa_not_required"
