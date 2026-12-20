"""Project access must belong to the new holder at acceptance, never a sibling session."""
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_access, pm_models
from vera_shared.office.registry.access_probes import PgAccessProbes
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import handoff, task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from office_access_kit import answer, enrolled, grant, world

pytestmark = pytest.mark.asyncio
KEY = {"room": "main", "task_id": "work"}
MODEL = {"executor_model": "gpt-6.1-terra"}


async def _task(db_factory, key="work", project="Vera", priority=1, **extra):
    await tasks.open_task(room="main", task_id=key, title="Work", paths=None, project=project,
                          agent="office_dashboard", auto_pickup=True, priority=priority)
    async with db_factory() as db:
        db.add(Item(kind="office_pm", id=key, body={"project": project, "access_required": True,
                                                  "models": ["terra"], **extra}))


async def _client(principal):
    return await register_instance(principal=principal, session=principal, client_info=MODEL)


async def test_grant_only_fallback_and_heartbeat(sqlite_db):
    client = await _client("dot")
    args = {**KEY, "agent": "dot", "instance": client["instance"], "lease_seconds": 300}
    await _task(sqlite_db)
    async with sqlite_db() as db:
        assert not await pm_access.configured(db, "Vera")
        assert await pm_access.can_execute(db, "Vera", client["instance_id"], utc_naive_now(), trusted=True)
    await grant()
    async with sqlite_db() as db:
        assert await pm_access.configured(db, "Vera")
        assert await pm_access.can_execute(db, "Vera", client["instance_id"], utc_naive_now(), trusted=False)
        task = await db.get(Task, ("main", "work"))
        task.responsible = "dot"
        await record_event(db, **KEY, kind="metadata_updated", agent="owner", source_kind="human",
                           data={"before": {"responsible": "old"}, "after": {"responsible": "dot"}})
    with pytest.raises(tasks.TaskBusy, match="project_access_required"):
        await tasks.claim(**args)
    await set_project_grants(room="main", project="Vera", principals=["dot"], changed_by="dima", reason="test")
    held = await tasks.claim(**args)
    await grant()
    assert (await tasks.claim(**args))["fencing_token"] == held["fencing_token"]


async def test_handoff_refusal_keeps_sender_and_offer(sqlite_db):
    for principal in ("claude", "dot"):
        await _client(principal)
    await grant()
    await _task(sqlite_db)
    held = await tasks.claim(**KEY, agent="claude", session="claude", lease_seconds=300)
    await handoff.offer(**KEY, agent="claude", to_agent="dot", fencing_token=held["fencing_token"])
    with pytest.raises(handoff.HandoffError, match="project_access_required"):
        await handoff.accept(**KEY, agent="dot", session="dot")
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "work"))
        assert row.lease_holder == "claude" and row.pending_handoff_to == "dot" and row.fencing_token == 1
    await set_project_grants(room="main", project="Vera", principals=["dot"], changed_by="dima", reason="test")
    assert (await handoff.accept(**KEY, agent="dot", session="dot"))["fencing_token"] == 2


async def test_next_skips_entire_denied_page(sqlite_db, monkeypatch):
    client = await _client("dot")
    await grant()
    await _task(sqlite_db, "a")
    await _task(sqlite_db, "b", access_required=False)
    monkeypatch.setattr(task_queue, "CANDIDATES", 1)
    result = await task_queue.next_task(room="main", agent="dot", session="dot", project="Vera", account=None,
                                        lease_seconds=300, instance=client["instance"])
    assert result["task_id"] == "b"
    async with sqlite_db() as db:
        assert not (await db.get(Task, ("main", "a"))).lease_holder


async def test_workspace_bound_to_instance_project_and_version(sqlite_db):
    ident, handle, probe, now = await world()
    sibling, other_handle = await enrolled()
    await _task(sqlite_db, workspace_id="ws-acer")
    async with sqlite_db() as db:
        for i in (ident, sibling):
            row = await db.get(Instance, i)
            row.client_info = {**MODEL, "session": "shared"}
        assert not await pm_access.can_execute(db, "Vera", ident, now, trusted=True)
    await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
    args = {**KEY, "agent": "claude", "lease_seconds": 300, "session": "shared"}
    for candidate in (None, other_handle):
        with pytest.raises(tasks.TaskBusy, match="project_access_required"):
            await tasks.claim(**args, instance=candidate)
    async with sqlite_db() as db:
        assert await pm_access.can_execute(db, " VERa ", ident, now, trusted=True)
        assert not await pm_access.can_execute(db, "Vera", ident, now, trusted=True, workspace_id="other")
        assert not await pm_access.can_execute(db, "Vera", ident, now + timedelta(minutes=30), trusted=True)
        task = await db.get(Task, ("main", "work"))
        assert await pm_models.eligible(db, task, utc_naive_now(), [sibling, ident]) == (ident,)
        task.project = "Other"
        assert not await pm_models.eligible(db, task, utc_naive_now(), [ident])
        task.project = "Vera"
    await grant()
    async with sqlite_db() as db:
        assert not await pm_access.can_execute(db, "Vera", ident, now, trusted=True)
        ws = await db.get(Workspace, "ws-acer")
        ws.revoked_at = utc_naive_now()
    async with sqlite_db() as db:
        assert not await pm_access.can_execute(db, "Vera", ident, now, trusted=True)
