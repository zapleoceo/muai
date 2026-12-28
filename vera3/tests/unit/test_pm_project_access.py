"""A project grant ranks people's sessions. Only a server executor is refused without its own grant."""
import sys
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import batch_quota, pm_access, pm_executor_selection
from vera_shared.office.registry.access_probes import PgAccessProbes
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import handoff, task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.timeutil import utc_naive_now

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from office_access_kit import answer, enrolled, grant, world

pytestmark = pytest.mark.asyncio
KEY = {"room": "main", "task_id": "work"}
MODEL = {"executor_model": "gpt-6.1-terra"}
SERVER = "broker-claude"


@pytest.fixture(autouse=True)
def confirmed_quota(monkeypatch):
    """Every session here has room in its subscription. The quota of a PM card: test_pm_model_routing."""
    async def share_left(s, instance_id, card):
        return 50.0

    monkeypatch.setattr(batch_quota, "share_left", share_left)


async def _task(db_factory, key="work", project="Vera", priority=1):
    await tasks.open_task(room="main", task_id=key, title="Work", paths=None, project=project,
                          agent="office_dashboard", auto_pickup=True, priority=priority)
    async with db_factory() as db:
        db.add(Item(kind="office_pm", id=key, body={"project": project, "access_required": True,
                                                  "models": ["terra"]}))


async def _client(principal):
    return await register_instance(principal=principal, session=principal, client_info=MODEL)


async def _allow(project, *names):
    await set_project_grants(room="main", project=project, principals=list(names), changed_by="dima", reason="test")


async def test_grant_limits_only_the_server_executor(sqlite_db):
    person, server = await _client("dot"), await _client(SERVER)
    await _task(sqlite_db)
    take = {**KEY, "agent": SERVER, "instance": server["instance"], "lease_seconds": 300}
    for listed in (False, True):
        if listed:
            await grant()
        async with sqlite_db() as db:
            assert await pm_access.configured(db, "Vera") is listed
            assert not await pm_access.can_execute(db, "Vera", person["instance_id"], utc_naive_now())
        with pytest.raises(tasks.TaskBusy, match="project_access_required"):
            await tasks.claim(**take)
    mine = {**KEY, "agent": "dot", "instance": person["instance"]}
    held = await tasks.claim(**mine, lease_seconds=300)
    assert (await tasks.claim(**mine, lease_seconds=300))["fencing_token"] == held["fencing_token"]
    await tasks.release(**mine, fencing_token=held["fencing_token"], status="open")
    await _allow("Vera", SERVER)
    assert (await tasks.claim(**take))["lease_holder"] == SERVER


@pytest.mark.parametrize("receiver", ["dot", SERVER])
async def test_handoff_refusal_keeps_sender_and_offer(sqlite_db, receiver):
    joined = {name: await _client(name) for name in ("claude", receiver)}
    await grant()
    await _task(sqlite_db)
    held = await tasks.claim(**KEY, agent="claude", session="claude", lease_seconds=300)
    await handoff.offer(**KEY, agent="claude", to_agent=receiver, fencing_token=held["fencing_token"])
    take = {**KEY, "agent": receiver, "session": receiver, "instance": joined[receiver]["instance"]}
    if receiver == SERVER:
        with pytest.raises(handoff.HandoffError, match="project_access_required"):
            await handoff.accept(**take)
        async with sqlite_db() as db:
            row = await db.get(Task, ("main", "work"))
            assert row.lease_holder == "claude" and row.pending_handoff_to == SERVER and row.fencing_token == 1
        await _allow("Vera", SERVER)
    assert (await handoff.accept(**take))["fencing_token"] == 2


@pytest.mark.parametrize(("principal", "expected"), [("dot", "a"), (SERVER, "b")])
async def test_next_skips_an_entire_denied_page(sqlite_db, monkeypatch, principal, expected):
    client = await _client(principal)
    await grant()
    await _allow("Office", SERVER)
    await _task(sqlite_db, "a")
    await _task(sqlite_db, "b", project="Office", priority=2)
    monkeypatch.setattr(task_queue, "CANDIDATES", 1)
    result = await task_queue.next_task(room="main", agent=principal, session=principal, project=None, account=None,
                                        lease_seconds=300, instance=client["instance"])
    assert result["task_id"] == expected


async def test_workspace_proof_marks_the_projects_own_executor(sqlite_db):
    ident, handle, probe, now = await world()
    sibling, other_handle = await enrolled()
    await _task(sqlite_db)
    async with sqlite_db() as db:
        for i in (ident, sibling):
            row = await db.get(Instance, i)
            row.client_info = {**MODEL, "session": "shared"}
        assert not await pm_access.can_execute(db, "Vera", ident, now)
    await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
    async with sqlite_db() as db:
        assert await pm_access.can_execute(db, " VERa ", ident, now)
        assert not await pm_access.can_execute(db, "Vera", sibling, now)
        assert not await pm_access.can_execute(db, "Vera", ident, now, workspace_id="other")
        assert not await pm_access.can_execute(db, "Vera", ident, now + timedelta(minutes=30))
        task = await db.get(Task, ("main", "work"))
        assert await pm_executor_selection.eligible(db, task, utc_naive_now(), [sibling, ident]) == (sibling, ident)
    # The sibling session has no proof of its own and still may take the card.
    held = await tasks.claim(**KEY, agent="claude", lease_seconds=300, session="shared", instance=other_handle)
    assert held["lease_holder"] == "claude"
    await grant()
    async with sqlite_db() as db:
        assert not await pm_access.can_execute(db, "Vera", ident, now)
        ws = await db.get(Workspace, "ws-acer")
        ws.revoked_at = utc_naive_now()
    async with sqlite_db() as db:
        assert not await pm_access.can_execute(db, "Vera", ident, now)


@pytest.mark.parametrize("change", ["revoke", "pause"])
async def test_next_rechecks_changes_between_selection_and_lock(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    client = await _client(SERVER)
    await _allow("Vera", SERVER)
    await _task(sqlite_db)
    request = {"room": "main", "agent": SERVER, "session": SERVER, "project": None, "account": None,
               "lease_seconds": 300, "instance": client["instance"]}
    assert await task_queue.next_task(**request, probe_only=True)
    candidates = task_queue._candidate_ids
    seen = []

    async def change_before_lock(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        async for key in candidates(*args, **kwargs):
            seen.append(key)
            if change == "pause":
                await pause_by_owner(room="main", task_id=key, reason="owner pause")
            else:
                await _allow("Vera", "dot")
            yield key

    monkeypatch.setattr(task_queue, "_candidate_ids", change_before_lock)
    assert await task_queue.next_task(**request) is None
    assert seen == ["work"]
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "work"))
        assert row.lease_holder is None
