"""Confirm an authenticated Room registration without applying any grants or editing a passport."""

import math
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.hub.room_binding import ConfirmedBinding
from vera_shared.hub.room_challenge import issue
from vera_shared.room.lease_check import verified_for_update

PENDING = "room_hub_pending"
VERIFIED = "room_hub_verified"


async def approve(
    db: AsyncSession,
    session: RoomLeaseInstanceRow,
    expected: ConfirmedBinding,
    *,
    same_owner: bool,
    online: bool,
) -> bool:
    """Under Room lease lock, accept only the exact server-recorded pending proposal."""
    from vera_shared.hub.room_binding import current_client

    if not same_owner or not online:
        return False
    if (session.instance_id, session.epoch) != (expected.instance_id, expected.epoch):
        return False
    agent = await db.scalar(
        select(HubAgentRow).where(HubAgentRow.id == expected.agent_id)
        .execution_options(populate_existing=True).with_for_update()
    )
    if current_client(session, agent, expected, same_owner=same_owner, online=online) is None:
        return False
    key = session.instance_id
    pending = await db.get(Item, (PENDING, key), with_for_update=True, populate_existing=True)
    if not pending or not isinstance(pending.body, dict):
        return False
    proposal = pending.body.get("proposal")
    if not isinstance(proposal, dict) or proposal != asdict(expected):
        return False
    if any(type(proposal[k]) is not int for k in ("epoch", "agent_id", "access_generation")):
        return False
    await db.delete(pending)
    expires = pending.body.get("expires")
    now = datetime.now(UTC).timestamp()
    if type(expires) not in (int, float) or not now < expires <= now + 60 or not math.isfinite(expires):
        return False
    await db.merge(Item(kind=VERIFIED, id=key, body={**asdict(expected), "principal": session.principal}))
    await db.flush()
    return True



async def begin(db: AsyncSession, principal: str, handle: str) -> str:
    session = await verified_for_update(db, principal, handle)
    await db.execute(delete(Item).where(Item.kind == PENDING, Item.id == session.instance_id))
    return await issue(db, session)


async def confirm(
    db: AsyncSession, principal: str, handle: str, expected: ConfirmedBinding,
    *, same_owner: bool, online: bool,
) -> bool:
    session = await verified_for_update(db, principal, handle)
    return await approve(db, session, expected, same_owner=same_owner, online=online)


async def verified_clients(
    db: AsyncSession, eligible: set[tuple[str, int]], *, lock: bool = False,
) -> dict[tuple[str, int], int]:
    """Read only online, same-owner registrations selected by the server. Never authorizes edits."""
    if not eligible:
        return {}
    rows = await db.execute(
        select(Item.id, Item.body, RoomLeaseInstanceRow.epoch, RoomLeaseInstanceRow.principal)
        .join(RoomLeaseInstanceRow, RoomLeaseInstanceRow.instance_id == Item.id)
        .where(Item.kind == VERIFIED, Item.id.in_({key for key, _ in eligible}))
    )
    proofs = {}
    for key, body, epoch, principal in rows:
        if not isinstance(body, dict) or (key, epoch) not in eligible:
            continue
        if not principal or body.get("principal") != principal or body.get("instance_id") != key or body.get("epoch") != epoch:
            continue
        if any(type(body.get(k)) is not int for k in ("epoch", "agent_id", "access_generation")):
            continue
        proofs[key, epoch] = (body["agent_id"], body["access_generation"])
    if not proofs:
        return {}
    query = select(HubAgentRow.id, HubAgentRow.access_generation).where(
        HubAgentRow.enabled.is_(True), HubAgentRow.id.in_({i for i, _ in proofs.values()})
    )
    active = set(await db.execute(query.with_for_update() if lock else query))
    return {key: pair[0] for key, pair in proofs.items() if pair in active}
