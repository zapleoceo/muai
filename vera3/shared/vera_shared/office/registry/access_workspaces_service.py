"""Workspace, в которых исполнитель может подтвердить доступ к проекту, — только владелец
(access_workspaces_cli; пульт позже). Запись: workspace_id → room/project/repo, принципал,
машина, путь checkout. Один проект комнаты — один репозиторий среди живых записей.
Изменить запись нельзя: смена = отзыв + новая запись с новым workspace_id. Регистрация и
отзыв берут исключительную блокировку политики (#8917): отзыв ждёт идущих office_accept."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow
from vera_shared.office.registry import access_repo as repo
from vera_shared.office.routing.grants_service import PRINCIPAL_RE, ROOM_RE
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import project_key
from vera_shared.timeutil import utc_naive_now

REPO_RE = re.compile(r"^[a-z0-9_.-]{1,100}/[a-z0-9_.-]{1,100}$")
WORKSPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
ABSOLUTE_RE = re.compile(r"^(/|[A-Za-z]:[\\/])")


@dataclass(frozen=True)
class WorkspaceGrant:
    workspace_id: str
    room: str
    project: str
    repo: str
    principal: str
    machine: str
    path: str


@dataclass(frozen=True)
class WorkspaceView:
    workspace_id: str
    room: str
    project_key: str
    repo: str
    principal: str
    machine: str
    path: str
    created_by: str
    revoked_at: datetime | None


def _clean(w: WorkspaceGrant) -> WorkspaceGrant:
    repo_name, machine, path = w.repo.strip().casefold(), w.machine.strip(), w.path.strip()
    if not (WORKSPACE_RE.match(w.workspace_id) and ROOM_RE.match(w.room)
            and REPO_RE.match(repo_name) and PRINCIPAL_RE.match(w.principal)
            and 0 < len(machine) <= 128 and len(path) <= 400 and ABSOLUTE_RE.match(path)):
        raise ValueError(f"bad workspace {w.workspace_id!r}: check id, room, repo owner/name, "
                         "principal, machine and an absolute path")
    return WorkspaceGrant(w.workspace_id, w.room, project_key(w.project), repo_name,
                          w.principal, machine, path)


def _who(by: str, reason: str) -> tuple[str, str]:
    if not by.strip() or len(by) > 64:
        raise ValueError("by must name who changes the workspace")
    if not reason.strip():
        raise ValueError("a reason is required for every workspace change")
    return by.strip(), reason.strip()


async def register_workspace(grant: WorkspaceGrant, *, by: str, reason: str) -> None:
    w, (created_by, why) = _clean(grant), _who(by, reason)
    async with get_session() as s:
        await hold_policy(s, exclusive=True)
        for row in await repo.all_workspaces(s):
            if row.workspace_id == w.workspace_id:
                raise ValueError(f"workspace {w.workspace_id} exists; pick a new id")
            if (row.revoked_at is None and (row.room, row.project_key) == (w.room, w.project)
                    and row.repo != w.repo):
                raise ValueError(f"{w.room}/{w.project} is bound to another repo by "
                                 f"{row.workspace_id}; revoke it first")
        s.add(OfficeAccessWorkspaceRow(
            workspace_id=w.workspace_id, room=w.room, project_key=w.project, repo=w.repo,
            principal=w.principal, machine=w.machine, path=w.path, created_by=created_by,
            reason=why))
        await s.commit()


async def revoke_workspace(workspace_id: str, *, by: str, reason: str) -> bool:
    """False — уже отозван или неизвестен. Пробы и результаты workspace удаляются сразу."""
    revoked_by, why = _who(by, reason)
    async with get_session() as s:
        await hold_policy(s, exclusive=True)
        row = await repo.workspace_for_update(s, workspace_id)
        if row is None or row.revoked_at is not None:
            return False
        row.revoked_at, row.revoked_by, row.revoke_reason = utc_naive_now(), revoked_by, why
        await repo.forget_workspace_results(s, workspace_id)
        await s.commit()
    return True


async def list_workspaces() -> list[WorkspaceView]:
    async with get_session() as s:
        rows = await repo.all_workspaces(s)
        return [WorkspaceView(r.workspace_id, r.room, r.project_key, r.repo, r.principal,
                              r.machine, r.path, r.created_by, r.revoked_at) for r in rows]
