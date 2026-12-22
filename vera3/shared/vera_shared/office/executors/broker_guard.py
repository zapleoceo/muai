"""Проверка перед PR: допуск не отозван, а репозиторий тот же, что доказан при приёме.

Доказанный репозиторий — запись workspace владельца (PgAccessProbes сверяет с ней ответ
брокера). Прогон идёт долго, поэтому допуск и запись читаются заново."""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_pr import github_repos
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.registry import access_repo
from vera_shared.office.routing import policy_repo


async def registered_repo(who: LeaseHolder, project_key: str) -> str | None:
    async with get_session() as s:
        ident = await access_repo.live_workspace_id(s, ACCESS_ROOM, project_key, who.principal,
                                                    who.instance_id)
        row = await access_repo.workspace(s, ident) if ident else None
        return row.repo if row is not None else None


async def handover_problem(who: LeaseHolder, run: ActiveRun) -> str | None:
    """Код причины, по которой PR открывать нельзя; None — можно."""
    async with get_session() as s:
        grant = await policy_repo.current_grant(s, ACCESS_ROOM, run.project_key)
        if who.principal not in policy_repo.principals_of(grant):
            return "grant_revoked"
    repo = await registered_repo(who, run.project_key)
    if repo is None:
        return "workspace_revoked"
    target = github_repos().get(run.project_key)
    if (run.repo is not None and run.repo != repo) or (
            target is not None and target.casefold() != repo):
        return "repo_mismatch"
    return None
