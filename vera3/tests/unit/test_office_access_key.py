"""Один ключ доступа у `Vera` и `muai`: допуск, рабочая папка и репозиторий общие, путь раздачи свой."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task, router
from sqlalchemy import select, update
from test_office_broker_executor import MODEL, PRINCIPAL, env  # noqa: F401
from vera_shared.db.models_office_routing import (
    OfficeProjectGrantRow,
    OfficeRoutingRuleRow,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import pm_access
from vera_shared.office.dispatch import canary, live
from vera_shared.office.executors.broker_access import WorkspaceChecks
from vera_shared.office.executors.broker_adapter import BrokerExecutor
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    register_workspace,
)
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.grants_service import (
    project_grant_history,
    set_project_grants,
)
from vera_shared.office.routing.project_key import (
    BadProjectKey,
    access_key,
    access_key_or_none,
    project_key,
)
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now


@pytest.mark.parametrize("name", ["Vera", " VERA ", "vera3", "muai"])
def test_names_of_one_repository_share_the_access_key(name) -> None:
    assert access_key(name) == access_key_or_none(name) == "muai"


def test_other_projects_and_the_pickup_key_are_unchanged() -> None:
    assert (access_key("SIM"), access_key("office")) == ("sim", "office")
    assert project_key("Vera") == "vera"
    assert access_key_or_none(None) is None and access_key_or_none("Вера") is None
    with pytest.raises(BadProjectKey):
        access_key("Вера")


def test_shared_access_leaves_each_name_on_its_own_pickup_path(monkeypatch) -> None:
    monkeypatch.setenv(canary.ENV, "vera,sim")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    assert canary.executor_projects() == {"muai", "sim"}
    assert canary.is_canary("Vera") and not is_self_pickup("Vera")
    assert is_self_pickup("muai") and not canary.is_canary("muai")


async def _workspace(workspace_id: str, principal: str, machine: str, path: str) -> None:
    await register_workspace(WorkspaceGrant(workspace_id, "main", "Vera", "zapleoceo/muai", principal,
                                            machine, path), by="owner", reason="тест")


async def _granted(*principals: str, project: str = "Vera") -> None:
    await set_project_grants(room="main", project=project, principals=list(principals),
                             changed_by="owner", reason="тест")


@pytest.mark.asyncio
async def test_a_grant_for_either_name_is_the_same_grant(sqlite_db) -> None:
    await _granted("claude")
    await _granted("claude", "dot", project="muai")
    async with sqlite_db() as s:
        rows = (await s.scalars(select(OfficeProjectGrantRow).order_by(OfficeProjectGrantRow.version))).all()
    assert [(r.project, r.version, r.principals) for r in rows] == [
        ("muai", 1, ["claude"]), ("muai", 2, ["claude", "dot"])]


@pytest.mark.asyncio
async def test_a_record_under_the_old_key_stays_in_the_history_and_gives_nothing(sqlite_db) -> None:
    async with sqlite_db() as s:
        s.add(OfficeProjectGrantRow(room="main", project="vera", version=1, principals=["codex"],
                                    changed_by="dima", reason="прежний ключ"))
        await s.commit()
    await _granted("claude", project="muai")
    async with sqlite_db() as s:
        assert policy_repo.principals_of(await policy_repo.current_grant(s, "main", "Vera")) == {"claude"}
    for name in ("Vera", "muai"):
        assert [(g.project, g.version, g.principals) for g in await project_grant_history("main", name)] == [
            ("vera", 1, ("codex",)), ("muai", 1, ("claude",))]


@pytest.mark.asyncio
async def test_a_server_workspace_does_not_ask_a_laptop_for_proof(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("OFFICE_ROOM", "main")
    await _granted("claude", PRINCIPAL)
    await _workspace("ws-server", PRINCIPAL, "server", "/var/lib/aibroker/executor-workspaces/muai")
    async with sqlite_db() as s:
        assert await pm_access.verifiable(s, "Vera")
        assert not await pm_access.verifiable(s, "Vera", on_device=True)
    await _workspace("ws-acer", "claude", "acer", "D:/Projects/Vera")
    async with sqlite_db() as s:
        assert await pm_access.verifiable(s, "Vera", on_device=True)


@pytest.mark.asyncio
async def test_a_server_workspace_leaves_a_granted_laptop_its_own_project(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("OFFICE_ROOM", "main")
    laptop = (await register_instance(principal="claude"))["instance_id"]
    server = (await register_instance(principal=PRINCIPAL))["instance_id"]
    await _granted("claude", PRINCIPAL)
    await _workspace("ws-server", PRINCIPAL, "server", "/var/lib/aibroker/executor-workspaces/muai")
    now = utc_naive_now()
    async with sqlite_db() as s:
        assert await pm_access.can_execute(s, "Vera", laptop, now)
        assert not await pm_access.has_checkout(s, "Vera", laptop, now)
        assert not await pm_access.can_execute(s, "Vera", server, now)
    await _workspace("ws-acer", "claude", "acer", "D:/Projects/Vera")
    async with sqlite_db() as s:
        assert not await pm_access.can_execute(s, "Vera", laptop, now)


@pytest.mark.asyncio
async def test_server_executor_runs_a_vera_card_in_the_muai_workspace(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv(canary.ENV, "vera")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    broker, access = FakeBroker(projects=frozenset({"muai"})), PgProjectAccess("main")
    (worker,) = parse_workers(f"{PRINCIPAL}=claude:{MODEL}@acc-main")
    executor = BrokerExecutor(worker, broker, access=access)
    await executor.register()
    await _granted(PRINCIPAL, project="muai")
    await _workspace("aibroker-claude-muai", PRINCIPAL, "server",
                     "/var/lib/aibroker/executor-workspaces/muai")
    async with sqlite_db() as s:
        s.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                   changed_by="test", reason="тест"))
        await s.commit()
    checks = WorkspaceChecks(broker, access, clock=lambda: datetime.now(UTC))
    assert await checks.refresh(executor.holder) == {"muai": "ok"}
    await executor.tick()
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(project="Vera"))
        await s.commit()

    routed = router()
    routed._directory._access = access
    assert await live.offer_due(routed, "main", "t1") == 1
    await executor.tick()
    assert [r.project_key for r in broker.submitted] == ["muai"]
