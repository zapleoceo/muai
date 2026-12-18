"""Opt-in admission for verified Room executor instances. Read and enrollment stay open."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.registry import registry_repo
from vera_shared.office.registry.rows import readiness_of
from vera_shared.room.lease_instances import LeaseGate, LeaseIdentity

from vera_mcp import office_rules
from vera_mcp.room_common import check_session

ACTORS = "OFFICE_PASSPORT_REQUIRED_ACTORS"
BINDINGS = "OFFICE_PASSPORT_BINDINGS"


class PassportRequired(ValueError):
    """Public refusal contains no supplied metadata, instance handle or other secret."""


def _binding(principal: str, ident: LeaseIdentity) -> str:
    try:
        config = json.loads(os.getenv(BINDINGS, "{}"))
        bindings = config[principal]
        expected = bindings[ident.instance_id]
        if not isinstance(expected, str) or not expected.strip() or len(expected) > 128:
            raise ValueError
        if list(bindings.values()).count(expected) != 1:
            raise ValueError
        return check_session(principal, expected) or ""
    except (ValueError, TypeError, KeyError, AttributeError):
        raise PassportRequired("office passport: instance needs an approved session binding") from None


def admission(principal: str, session: str | None = None, account: str | None = None) -> LeaseGate | None:
    """Only external handlers request the gate; owner and server paths keep their existing policy."""
    if principal not in {v.strip() for v in os.getenv(ACTORS, "").split(",") if v.strip()}:
        return None

    async def require(db: AsyncSession, ident: LeaseIdentity | None) -> tuple[str, str]:
        if ident is None:
            raise PassportRequired("office passport: register and supply the current instance")
        expected = _binding(principal, ident)
        if (session is not None and session != expected) or (account is not None and account != principal):
            raise PassportRequired("office passport: session or account does not match the approved binding")
        profile = await db.get(RoomLeaseInstanceRow, ident.instance_id)
        info = (profile.client_info or {}) if profile else {}
        if (profile is None or profile.principal != principal or profile.epoch != ident.epoch
                or profile.label != expected or not _present(info.get("executor_model"))):
            raise PassportRequired("office passport: register an exact model and approved session label")
        if (info.get("rules_version") != office_rules.VERSION or info.get("rules_digest") != office_rules.DIGEST
                or info.get("rules_epoch") != ident.epoch):
            raise PassportRequired("office passport: acknowledge the current rules for this epoch")
        stmt = (select(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident.instance_id)
                .with_for_update(read=True))
        registry = (await db.execute(stmt)).scalar_one_or_none()
        if (registry is None or registry.principal != principal or registry.account != principal
                or registry.epoch != ident.epoch or not _present(registry.machine) or not _present(registry.runtime)
                or not await registry_repo.checked_registration(db, ident.instance_id)):
            raise PassportRequired("office passport: send verified account, device and runtime via office_hello v2")
        if not readiness_of(registry).is_ready(datetime.now(UTC)):
            raise PassportRequired("office passport: pass the readiness probe for this epoch")
        return expected, principal

    return require


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())
