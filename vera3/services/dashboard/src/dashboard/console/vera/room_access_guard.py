"""Recheck a passport link in the transaction that changes the Hub client's rights."""

import hashlib

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.room.hub_pairing import VERIFIED, verified_clients
from vera_shared.timeutil import utc_naive_now

from dashboard.console.presence import lease_ends, presence_now


def binding_ref(ident: str, epoch: int, client: int) -> str:
    return hashlib.sha256(f"room-hub:{ident}:{epoch}:{client}".encode()).hexdigest()


async def lock_registration(db: AsyncSession, ref: str, client: int) -> bool:
    candidates = await db.execute(
        select(Instance.instance_id, Instance.epoch)
        .join(Item, Item.id == Instance.instance_id)
        .where(Item.kind == VERIFIED, cast(Item.body["agent_id"].as_string(), String) == str(client))
    )
    matches = [(i, e) for i, e in candidates if binding_ref(i, e, client) == ref]
    if len(matches) != 1:
        return False
    ident, epoch = matches[0]
    now = utc_naive_now()
    row = (await db.execute(
        select(Instance, Reg, *lease_ends(now))
        .join(Reg, Reg.executor_id == Instance.instance_id)
        .where(Instance.instance_id == ident, Instance.epoch == epoch,
               Reg.epoch == epoch, Reg.principal == Instance.principal,
               Reg.status.not_in(("disabled", "offline")))
        .execution_options(populate_existing=True).with_for_update(of=(Instance, Reg))
    )).one_or_none()
    if not row:
        return False
    instance, reg, held, work = row
    if not presence_now(instance.principal, epoch, instance.client_info,
                        instance.last_seen_at, reg, held, work, now).alive:
        return False
    return (await verified_clients(db, {(ident, epoch)}, lock=True)).get((ident, epoch)) == client
