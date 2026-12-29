"""An operator may pin one existing Room instance to one immutable, approved workspace."""
from __future__ import annotations

import os

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.registry import access_repo
from vera_shared.office.routing.policy_repo import current_grant
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room.lease_check import resolve_instance

from vera_mcp.tool_errors import AccessToolsDisabled

ENV = "OFFICE_PROBE_BINDING"


class ProbeBinding(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, str_min_length=1, str_max_length=400)

    principal: str
    instance_id: str = Field(pattern=r"^li_[0-9a-f]{16}$")
    epoch: int = Field(ge=1)
    session: str
    workspace_id: str
    room: str
    project: str
    machine: str
    repo: str
    path: str

    @property
    def access_key(self) -> str | None:
        return access_key_or_none(self.project)


def configured() -> ProbeBinding | None:
    raw = os.environ.get(ENV, "").strip()
    if not raw:
        return None
    try:
        return ProbeBinding.model_validate_json(raw)
    except ValidationError:
        # Never echo malformed operator input or enable a partial scope.
        return None


async def checked(principal: str, handle: str, *, hello: bool = False) -> ProbeBinding:
    scope = configured()
    if not scope or scope.principal != principal:
        raise AccessToolsDisabled
    async with get_session() as db:
        identity = await resolve_instance(db, principal, handle)
        if not identity or (identity.instance_id, identity.epoch) != (scope.instance_id, scope.epoch):
            raise AccessToolsDisabled
        instance = await db.get(RoomLeaseInstanceRow, identity.instance_id)
        info = instance.client_info or {}
        if info.get("session") != scope.session or not info.get("executor_model"):
            raise AccessToolsDisabled
        ws = await access_repo.workspace(db, scope.workspace_id)
        if (not ws or ws.revoked_at is not None
                or (ws.room, ws.project_key, ws.principal, ws.repo, ws.machine, ws.path) != (
                    scope.room, scope.access_key, principal, scope.repo, scope.machine, scope.path)):
            raise AccessToolsDisabled
        grant = await current_grant(db, scope.room, scope.project)
        if not grant or principal not in grant.principals:
            raise AccessToolsDisabled
        executor = await db.get(OfficeExecutorRow, scope.instance_id)
        if executor and (executor.status == "disabled" or (executor.epoch == identity.epoch and (
                executor.status not in ("enrolling", "offline") or executor.ready_until is not None))):
            raise AccessToolsDisabled
        if not hello and (not executor or executor.epoch != identity.epoch or executor.machine != ws.machine
                          or executor.account != principal or executor.projects_available != [scope.project]):
            raise AccessToolsDisabled
    return scope
