"""Who is gone: a registered name that is archived or has been silent for a day."""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.pm_presence import KEY, is_archived
from vera_shared.room.registration_cleanup import EXPIRED_AFTER


def _archived(inst: Instance, seen: datetime) -> bool:
    """The server mark, or the manager's answer about this very connection."""
    info = inst.client_info or {}
    state = info.get(KEY)
    return is_archived(info, seen) or (
        isinstance(state, dict) and state.get("epoch") == inst.epoch and state.get("status") == "archived")


async def presence_of(db: AsyncSession, names: Collection[str], now: datetime) -> dict[str, bool]:
    """Session or account name -> True if it was in touch within a day and is not archived.

    A name that was never registered is left out: it may be a person or a queue, silence proves nothing."""
    since = now - EXPIRED_AFTER
    session = Instance.client_info["session"].as_string()
    found: dict[str, bool] = {}
    for inst, reg in await db.execute(
            select(Instance, Reg).outerjoin(Reg, Reg.executor_id == Instance.instance_id)
            .where(or_(session.in_(names), Instance.label.in_(names), Instance.principal.in_(names)))
            .execution_options(populate_existing=True)):
        current = reg and reg.epoch == inst.epoch
        seen = max(inst.last_seen_at, reg.last_seen_at) if current else inst.last_seen_at
        here = seen > since and not _archived(inst, seen)
        for name in {(inst.client_info or {}).get("session"), inst.label, inst.principal}.intersection(names):
            found[name] = found.get(name, False) or here
    silent = [name for name, here in found.items() if not here]
    if silent:  # an old client writes to Room without its registration
        for pair in await db.execute(select(Message.from_session, Message.from_agent).where(
                Message.created_at > since, or_(Message.from_session.in_(silent), Message.from_agent.in_(silent)))
                .distinct()):
            found.update(dict.fromkeys(set(pair).intersection(silent), True))
    return found
