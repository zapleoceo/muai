"""Синтетика для тестов проб доступа (077): исполнитель, допуск, workspace владельца,
выданная проба и ответ на неё. Только для тестов."""
from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_access,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.registry import enrollment
from vera_shared.office.registry.access_probes import (
    IssuedProbe,
    PgAccessProbes,
    ProbeAnswer,
)
from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    register_workspace,
)
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room.lease_instances import register_instance

REPO = "zapleoceo/muai"
PATH = "D:/Projects/Vera-office"


async def enrolled(machine: str = "acer", principal: str = "claude") -> tuple[str, str]:
    issued = await register_instance(principal=principal)
    await enrollment.office_hello(principal, issued["instance"], enrollment.HelloClaim(
        "claude-code", machine, None, ("Vera",)))
    return issued["instance_id"], issued["instance"]


async def workspace(workspace_id: str = "ws-acer", principal: str = "claude",
                    machine: str = "acer", repo: str = REPO, path: str = PATH) -> str:
    await register_workspace(WorkspaceGrant(workspace_id, "main", "Vera", repo, principal,
                                            machine, path), by="dima", reason="тест")
    return workspace_id


async def grant() -> int:
    return await set_project_grants(room="main", project="Vera", principals=["claude"],
                                    changed_by="dima", reason="тест")


def answer(probe: IssuedProbe, *, ttl: timedelta = timedelta(minutes=30),
           **binding_changes: object) -> ProbeAnswer:
    binding = replace(probe.challenge.binding, **binding_changes)
    return ProbeAnswer(probe.challenge.nonce, binding, ttl, "a" * 40, "a" * 40)


async def world() -> tuple[str, str, IssuedProbe, datetime]:
    executor_id, handle = await enrolled()
    await grant()
    await workspace()
    now = datetime.now(UTC)
    probe = await PgAccessProbes("main").issue("claude", handle, "ws-acer", "Vera", now)
    return executor_id, handle, probe, now


GITHUB_URL = "https://github.com/zapleoceo/muai.git"


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "init.defaultBranch=master", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def git_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Рабочий репозиторий с origin на github.com и голый «origin» рядом, с одним коммитом."""
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git("init", "--bare", str(origin))
    git("init", str(work))
    git("commit", "--allow-empty", "-m", "one", cwd=work)
    git("remote", "add", "origin", GITHUB_URL, cwd=work)
    git("push", str(origin), "HEAD:refs/heads/master", cwd=work)
    return work, origin


def ls_remote_via(origin: Path) -> Callable[..., Any]:
    """ls-remote к github.com уходит в локальный голый репозиторий; прочее — как есть."""
    def run(argv: list[str], **kwargs: Any) -> Any:
        if "ls-remote" in argv:
            argv = [argv[0], "-c", f"url.{origin.as_uri()}.insteadOf={GITHUB_URL}", *argv[1:]]
        return subprocess.run(argv, **kwargs)
    return run


async def prove_access(db) -> None:
    """Live executors get the proof their registered workspace needs. SyntheticAccess writes none."""
    from sqlalchemy import select
    from vera_shared.db.models_office_access import (
        OfficeAccessResultRow,
        OfficeAccessWorkspaceRow,
    )
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.office.routing.policy_repo import current_grant
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    async with db() as s:
        for ws in (await s.scalars(select(OfficeAccessWorkspaceRow))).all():
            grant_row = await current_grant(s, ws.room, ws.project_key)
            for executor in (await s.scalars(select(OfficeExecutorRow).where(
                    OfficeExecutorRow.principal == ws.principal,
                    OfficeExecutorRow.machine == ws.machine))).all():
                await s.merge(OfficeAccessResultRow(
                    room=ws.room, project_key=ws.project_key, repo=ws.repo, principal=ws.principal,
                    workspace_id=ws.workspace_id, instance_id=executor.executor_id,
                    epoch=executor.epoch, grant_version=grant_row.version, nonce_sha256="0" * 64,
                    verified_at=now - timedelta(minutes=1), expires_at=now + timedelta(days=1),
                    evidence={}, accepted_at=now))
        await s.commit()
