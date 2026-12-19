"""Read the live OAuth ledger for the Telegram audience at either resource boundary."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.models_room_oauth import RoomOAuthClient, RoomOAuthGrant
from vera_shared.db.oauth_grants import grant_alive, grant_hash
from vera_shared.hub.telegram import (
    agent_generation,
    connector_generation,
    family_current,
    hub_family,
)


@dataclass(frozen=True)
class DuetGrant:
    client_id: str
    scopes: tuple[str, ...]
    expires: datetime
    family_id: str


async def current_grant(db: AsyncSession, token: str) -> DuetGrant | None:
    if not token or not duet.pinned_client():
        return None
    row = await db.scalar(select(RoomOAuthGrant).join(
        RoomOAuthClient, RoomOAuthClient.client_id == RoomOAuthGrant.client_id
    ).where(RoomOAuthGrant.token_hash == grant_hash(token)))
    if row is None or row.kind != "access":
        return None
    return _valid(row)


async def family_may_send(db: AsyncSession, family_id: str, scope: str = duet.SEND) -> bool:
    """Revocation deletes the whole family, so a pending or direct send dies with its grant."""
    if not family_id or not duet.pinned_client():
        return False
    if family_id.startswith(duet.HUB_FAMILY):
        # Rights and the connector generation are read on every check: a switch-off voids a pending send for good.
        return scope in duet.HUB_SCOPES and await family_current(db, family_id)
    rows = (await db.scalars(select(RoomOAuthGrant).join(
        RoomOAuthClient, RoomOAuthClient.client_id == RoomOAuthGrant.client_id
    ).where(RoomOAuthGrant.family_id == family_id))).all()
    for row in rows:
        grant = _valid(row)
        if grant is not None and scope in grant.scopes:
            return True
    return False


async def hub_grant(db: AsyncSession, agent: str) -> DuetGrant | None:
    """The hub's stand-in for an OAuth grant: live only while the agent keeps its hub rights."""
    generation, mine = await connector_generation(db), await agent_generation(db, agent)
    if not duet.pinned_client() or generation is None or mine is None:
        return None
    return DuetGrant(duet.pinned_client(), duet.HUB_SCOPES, datetime.max.replace(tzinfo=UTC),
                     hub_family(agent, generation, mine))


def _valid(row: RoomOAuthGrant) -> DuetGrant | None:
    if (not grant_alive(row) or row.actor != duet.ACTOR or not row.family_id
            or not duet.client_for_realm(duet.TELEGRAM, row.client_id)):
        return None
    try:
        data = json.loads(row.data_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    scopes = data.get("scopes")
    if (data.get("resource") != duet.RESOURCE or not isinstance(scopes, list)
            or not scopes or any(scope not in duet.SCOPES for scope in scopes)):
        return None
    return DuetGrant(row.client_id, tuple(scopes), row.expires_at.replace(tzinfo=UTC),
                     row.family_id)
