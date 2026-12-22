"""Project admission for new PM work. Reads only current Office policy and local proofs."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_office_registry import OfficeExecutorRow as Executor
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.intake_common import office_room
from vera_shared.office.registry.access_probes import binding_of
from vera_shared.office.registry.access_truth import binding_holds
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import project_key_or_none


async def _workspace_policy(db, room, key):
    # A revoked workspace must never silently downgrade the project to grant-only access.
    return await db.scalar(select(exists().where(Workspace.room == room, Workspace.project_key == key)))


async def configured(db: AsyncSession, project: str) -> bool:
    room, key = office_room(), project_key_or_none(project)
    if not key:
        return False
    return bool(await policy_repo.current_grant(db, room, key) or await _workspace_policy(db, room, key))


async def verifiable(db: AsyncSession, project: str) -> bool:
    """A workspace proof can exist only with both a grant and a registered workspace."""
    room, key = office_room(), project_key_or_none(project)
    return bool(key and await policy_repo.current_grant(db, room, key) and await _workspace_policy(db, room, key))


async def can_execute(db: AsyncSession, project: str, instance_id: str, now: datetime, *,
                      trusted: bool, workspace_id: str | None = None, bound: bool = True) -> bool:
    """A principal grant suffices unless this project requires a verified checkout."""
    if not trusted:
        return True
    room, key = office_room(), project_key_or_none(project)
    if not key or workspace_id is not None and (not isinstance(workspace_id, str) or not workspace_id):
        return False
    await hold_policy(db, exclusive=False)
    grant = await policy_repo.current_grant(db, room, key)
    needs_proof = workspace_id is not None or await _workspace_policy(db, room, key)
    if not grant:
        # No server policy: the existing client still checks its own resources.
        return not needs_proof
    instance = await db.get(Instance, instance_id, populate_existing=True)
    if not instance or instance.principal not in policy_repo.principals_of(grant):
        return False
    if not needs_proof:
        return True
    if not bound:
        return False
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
