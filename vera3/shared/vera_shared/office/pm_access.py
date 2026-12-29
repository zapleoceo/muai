"""What the Office policy says about a session: rank for people's sessions, a hard limit for server executors."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_office_registry import OfficeExecutorRow as Executor
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.intake_common import office_room
from vera_shared.office.registry.access_probes import binding_of
from vera_shared.office.registry.access_truth import binding_holds
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key_or_none

# broker_config accepts only such accounts for executors that run on the server without a person.
_SERVER = "broker-"
# Their workspaces live on the server (broker_hello.MACHINE), never on a person's computer.
_SERVER_MACHINE = "server"


async def _workspace_policy(db, room, key, *, on_device=False):
    # A revoked workspace must never silently downgrade the project to grant-only access.
    where = [Workspace.room == room, Workspace.project_key == key]
    if on_device:
        where.append(Workspace.machine != _SERVER_MACHINE)
    return await db.scalar(select(exists().where(*where)))


async def configured(db: AsyncSession, project: str | None) -> bool:
    """The project has its own list of executors. They are asked first, see common_pool.own_executor."""
    room, key = office_room(), access_key_or_none(project)
    if not key:
        return False
    return bool(await policy_repo.current_grant(db, room, key) or await _workspace_policy(db, room, key))


async def verifiable(db: AsyncSession, project: str, *, on_device: bool = False) -> bool:
    """A workspace proof can exist only with both a grant and a registered workspace.
    on_device: on a person's computer. A workspace of the server proves nothing about Acer or Asus."""
    room, key = office_room(), access_key_or_none(project)
    return bool(key and await policy_repo.current_grant(db, room, key)
                and await _workspace_policy(db, room, key, on_device=on_device))


async def can_execute(db: AsyncSession, project: str, instance_id: str, now: datetime, *,
                      workspace_id: str | None = None) -> bool:
    """The project's grant names this account. A project with workspaces also needs a verified checkout.
    A workspace of the server binds only server executors, a person's session cannot prove it."""
    room, key = office_room(), access_key_or_none(project)
    if not key or workspace_id is not None and (not isinstance(workspace_id, str) or not workspace_id):
        return False
    await hold_policy(db, exclusive=False)
    grant = await policy_repo.current_grant(db, room, key)
    instance = await db.get(Instance, instance_id, populate_existing=True) if grant else None
    if not instance or instance.principal not in policy_repo.principals_of(grant):
        return False
    if workspace_id is None and not await _workspace_policy(
            db, room, key, on_device=not is_server(instance.principal)):
        return True
    # Same order as office_accept. Hold the machine and proof through the lease commit.
    executor = await db.get(Executor, instance_id, with_for_update={"read": True}, populate_existing=True)
    if (not executor or executor.epoch != instance.epoch or executor.principal != instance.principal
            or executor.status in {"disabled", "offline", "sleeping", "quota"}):
        return False
    at = now.astimezone(UTC).replace(tzinfo=None) if now.tzinfo else now
    proof = await db.get(Proof, (room, instance_id, key), with_for_update={"read": True}, populate_existing=True)
    return bool(proof and proof.epoch == instance.epoch and proof.principal == instance.principal
                and proof.verified_at <= at < proof.expires_at
                and (workspace_id is None or proof.workspace_id == workspace_id)
                and await binding_holds(db, binding_of(proof)))


async def has_checkout(db: AsyncSession, project: str, instance_id: str, now: datetime) -> bool:
    """A verified checkout of this project where this session works. A grant alone proves no tools."""
    instance = await db.get(Instance, instance_id)
    return bool(instance and await verifiable(db, project, on_device=not is_server(instance.principal))
                and await can_execute(db, project, instance_id, now))


def is_server(principal: str) -> bool:
    return principal.startswith(_SERVER)


async def server_barred(db: AsyncSession, project: str | None, principal: str, instance_id: str | None,
                        now: datetime) -> bool:
    """A server executor runs without a person, so it stays inside the projects configured for it."""
    return is_server(principal) and not (
        instance_id and await can_execute(db, project or "", instance_id, now))


async def granted_projects(db: AsyncSession, instance_id: str, now: datetime) -> list[str]:
    """Projects this session may execute now, by the check of server_barred. Grants nothing."""
    query = select(Grant.project).where(Grant.room == office_room()).distinct()
    keys = {key for name in await db.scalars(query) if (key := access_key_or_none(name))}
    return sorted([key for key in keys if await can_execute(db, key, instance_id, now)])
