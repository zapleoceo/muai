"""Серверная правда для привязок AccessBinding из Postgres (миграции 074, 075, 077).

Привязка жива, пока workspace владельца не отозван и даёт ту же комнату, проект,
репозиторий и принципала; версия допуска та же; экземпляр текущий с той же эпохой и
принципалом; машина его исполнителя — та, за которой владелец закрепил workspace. Смена
машины исполнителя сериализована с office_accept блокировкой строки исполнителя."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow
from vera_shared.office.registry import access_repo as repo
from vera_shared.office.registry.access_contract import AccessBinding


def workspace_covers(row: OfficeAccessWorkspaceRow | None, binding: AccessBinding) -> bool:
    """Живой workspace владельца с теми же комнатой, проектом, репозиторием и принципалом."""
    return (row is not None and row.revoked_at is None
            and (row.room, row.project_key, row.repo, row.principal)
            == (binding.room, binding.project_key, binding.repo, binding.principal))


async def binding_holds(s: AsyncSession, binding: AccessBinding) -> bool:
    b = binding
    ws = await repo.workspace(s, b.workspace_id)
    if not workspace_covers(ws, b) or ws is None:
        return False
    if await repo.grant_version(s, b.room, b.project_key) != b.grant_version:
        return False
    executor = await repo.current_executor(s, b.instance_id)
    return (executor is not None and executor.principal == b.principal
            and executor.epoch == b.epoch and executor.machine == ws.machine)
