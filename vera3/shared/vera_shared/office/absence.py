"""Who is gone: an executor that is archived by its manager, silent for a day or already removed for its silence."""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_presence import KEY
from vera_shared.room.personal import PERMANENT_NAMES

ABSENT_AFTER = timedelta(days=1)


def _archived(inst: Instance) -> bool:
    """The manager's answer about this very connection."""
    state = (inst.client_info or {}).get(KEY)
    return isinstance(state, dict) and state.get("epoch") == inst.epoch and state.get("status") == "archived"


async def _former(db: AsyncSession, names: set[str]) -> set[str]:
    """Unregistered names that worked in Room as sessions: their registrations were removed, see session_forget."""
    names = {name for name in names if name != SERVER_DISPATCHER and name.casefold() not in PERMANENT_NAMES}
    if not names:
        return set()
    return {name for column in (Event.session, Message.from_session)
            for name in await db.scalars(select(column).where(column.in_(names)).distinct())}


async def _writing(db: AsyncSession, since: datetime, silent: set[tuple[str, str]],
                   archived: set[tuple[str, str]]) -> set[str]:
    """An old client writes to Room without its registration. Another session of the account is not this one."""
    names = {name for _, name in silent}
    if not names:
        return set()
    found = set()
    for pair in await db.execute(select(Message.from_agent, Message.from_session).where(
            Message.created_at > since, or_(Message.from_session.in_(names), Message.from_agent.in_(names)))
            .distinct()):
        agent, session = pair
        if (agent, session) not in archived:
            found |= {name for principal, name in silent if principal == agent and name in (agent, session)}
    return found


async def presence_of(db: AsyncSession, names: Collection[str], now: datetime) -> dict[str, bool]:
    """Session or account name -> True if its registration is valid and it was in touch within a day.

    Messages speak only for a registered silent client: nothing written earlier brings back an archived or a removed
    one, only a new registration does. A name that never worked here is left out: it may be a person or a queue."""
    since = now - ABSENT_AFTER
    session = Instance.client_info["session"].as_string()
    found: dict[str, bool] = {}
    silent: set[tuple[str, str]] = set()
    archived: set[tuple[str, str]] = set()
    for inst, reg in await db.execute(
            select(Instance, Reg).outerjoin(Reg, Reg.executor_id == Instance.instance_id)
            .where(or_(session.in_(names), Instance.label.in_(names), Instance.principal.in_(names)))
            .execution_options(populate_existing=True)):
        current = reg and reg.epoch == inst.epoch
        seen = max(inst.last_seen_at, reg.last_seen_at) if current else inst.last_seen_at
        own = (inst.client_info or {}).get("session")
        gone = _archived(inst)
        if gone:
            archived.add((inst.principal, own or inst.label))
        for name in {own, inst.label, inst.principal}.intersection(names):
            found[name] = found.get(name, False) or (seen > since and not gone)
            if not gone:
                silent.add((inst.principal, name))
    found.update(dict.fromkeys(await _former(db, set(names) - found.keys()), False))
    silent = {pair for pair in silent if not found[pair[1]]}
    found.update(dict.fromkeys(await _writing(db, since, silent, archived), True))
    return found
