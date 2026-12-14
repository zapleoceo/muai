"""Принятый ответ исполнителя живёт, пока совпадает серверная правда: отзыв workspace,
новая версия допуска, resume экземпляра, смена машины исполнителя и истечение срока
убирают проект из снимка. Регистрация workspace — без конфликтов; чтение — в транзакции
вызывающего (office_accept)."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from vera_shared.db.models_office_access import (
    OfficeAccessProbeRow,
    OfficeAccessResultRow,
    OfficeAccessWorkspaceRow,
)
from vera_shared.office.registry import enrollment
from vera_shared.office.registry.access_probes import PgAccessProbes
from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    list_workspaces,
    register_workspace,
    revoke_workspace,
)
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.room.lease_instances import register_instance

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import PATH, REPO, answer, grant, workspace, world  # noqa: E402

pytestmark = pytest.mark.asyncio


async def accepted() -> tuple[str, str, int, datetime]:
    executor_id, handle, probe, now = await world()
    await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
    epoch = probe.challenge.binding.epoch
    assert await PgProjectAccess("main").verified(executor_id, epoch, now) == {"vera"}
    return executor_id, handle, epoch, now


async def _gone(executor_id: str, epoch: int, now: datetime) -> bool:
    return await PgProjectAccess("main").verified(executor_id, epoch, now) == frozenset()


async def test_revoking_the_workspace_drops_its_results_and_probes(sqlite_db) -> None:
    executor_id, handle, epoch, now = await accepted()
    await PgAccessProbes("main").issue("claude", handle, "ws-acer", "Vera", now)
    assert await revoke_workspace("ws-acer", by="dima", reason="ноутбук сдан")
    assert not await revoke_workspace("ws-acer", by="dima", reason="повтор")
    assert await _gone(executor_id, epoch, now)
    async with sqlite_db() as s:
        left = [(await s.execute(select(func.count()).select_from(t))).scalar_one()
                for t in (OfficeAccessProbeRow, OfficeAccessResultRow)]
        row = await s.get(OfficeAccessWorkspaceRow, "ws-acer")
    assert left == [0, 0]
    assert (row.revoked_by, row.revoke_reason) == ("dima", "ноутбук сдан")


async def test_a_new_grant_version_revokes(sqlite_db) -> None:
    executor_id, _, epoch, now = await accepted()
    await grant()
    assert await _gone(executor_id, epoch, now)


async def test_an_instance_resume_revokes(sqlite_db) -> None:
    executor_id, handle, epoch, now = await accepted()
    await register_instance(principal="claude", resume=handle)
    assert await _gone(executor_id, epoch, now)


async def test_the_executor_moving_to_another_machine_revokes(sqlite_db) -> None:
    executor_id, handle, epoch, now = await accepted()
    await enrollment.office_hello("claude", handle, enrollment.HelloClaim(
        "claude-code", "other", None, ("Vera",)))
    assert await _gone(executor_id, epoch, now)


async def test_a_hello_on_the_same_machine_keeps_access(sqlite_db) -> None:
    executor_id, handle, epoch, now = await accepted()
    await enrollment.office_hello("claude", handle, enrollment.HelloClaim(
        "claude-code", "acer", None, ()))
    assert not await _gone(executor_id, epoch, now)


async def test_the_workspace_handed_to_another_owner_revokes(sqlite_db) -> None:
    executor_id, _, epoch, now = await accepted()
    await revoke_workspace("ws-acer", by="dima", reason="передан codex")
    await workspace("ws-acer-codex", principal="codex")
    assert await _gone(executor_id, epoch, now)


async def test_a_result_lives_only_until_its_ttl(sqlite_db) -> None:
    executor_id, _, epoch, now = await accepted()
    assert not await _gone(executor_id, epoch, now + timedelta(minutes=29))
    assert await _gone(executor_id, epoch, now + timedelta(minutes=30))


async def test_a_fresh_answer_replaces_the_previous_one(sqlite_db) -> None:
    executor_id, handle, epoch, now = await accepted()
    later = now + timedelta(minutes=20)
    probe = await PgAccessProbes("main").issue("claude", handle, "ws-acer", "Vera", later)
    await PgAccessProbes("main").answer("claude", handle, answer(probe), later)
    assert not await _gone(executor_id, epoch, now + timedelta(minutes=45))
    async with sqlite_db() as s:
        count = (await s.execute(select(func.count()).select_from(
            OfficeAccessResultRow))).scalar_one()
    assert count == 1


async def test_access_reads_in_the_callers_transaction(sqlite_db) -> None:
    executor_id, _, epoch, now = await accepted()
    access = PgProjectAccess("main")
    async with sqlite_db() as s:
        assert await access.verified(executor_id, epoch, now, session=s) == {"vera"}
        await s.commit()
    await revoke_workspace("ws-acer", by="dima", reason="отзыв")
    async with sqlite_db() as s:
        assert await access.verified(executor_id, epoch, now, session=s) == frozenset()


async def test_registration_refuses_conflicts(sqlite_db) -> None:
    await workspace()
    with pytest.raises(ValueError, match="exists"):
        await workspace()
    with pytest.raises(ValueError, match="another repo"):
        await workspace("ws-2", repo="someone/else")
    bad = (WorkspaceGrant("WS 3", "main", "vera", REPO, "claude", "acer", PATH),
           WorkspaceGrant("ws-3", "main", "vera", "not-a-repo", "claude", "acer", PATH),
           WorkspaceGrant("ws-3", "main", "vera", REPO, "claude", "acer", "relative/path"),
           WorkspaceGrant("ws-3", "main", "bad key", REPO, "claude", "acer", PATH))
    for entry in bad:
        with pytest.raises(ValueError):
            await register_workspace(entry, by="dima", reason="тест")
    with pytest.raises(ValueError, match="reason"):
        await register_workspace(WorkspaceGrant("ws-3", "main", "vera", REPO, "claude",
                                                "acer", PATH), by="dima", reason=" ")
    await revoke_workspace("ws-acer", by="dima", reason="замена")
    await workspace("ws-2", repo="someone/else")
    assert {w.workspace_id: w.revoked_at is None for w in await list_workspaces()} == {
        "ws-acer": False, "ws-2": True}
