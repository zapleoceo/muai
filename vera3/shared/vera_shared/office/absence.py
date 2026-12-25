"""Who is gone: an executor that is archived by its manager, silent for a day or already removed for its silence."""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.live_signal import last_heard, signal_of
from vera_shared.office.pm_presence import KEY
from vera_shared.room.personal import PERMANENT_NAMES

ABSENT_AFTER = timedelta(days=1)


def _archived(inst: Instance, now: datetime) -> bool:
    """The manager's answer about this very connection. A program that signals right now proves it wrong."""
    signal = signal_of(inst.client_info)
    if signal and signal.fresh(now):
        return False
    state = (inst.client_info or {}).get(KEY)
    return isinstance(state, dict) and state.get("epoch") == inst.epoch and state.get("status") == "archived"


async def _former(db: AsyncSession, names: set[str]) -> set[str]:
    """Unregistered names that worked in Room as sessions: their registrations were removed, see session_forget."""
    names = {name for name in names if name != SERVER_DISPATCHER and name.casefold() not in PERMANENT_NAMES}
    if not names:
        return set()
    return {name for column in (Event.session, Message.from_session)
            for name in await db.scalars(select(column).where(column.in_(names)).distinct())}


def not_writing_since(cut: datetime) -> ColumnElement[bool]:
    """No message of this registration's old client, which writes to Room without its instance.

    The client signs with its session, or with the label if no session is bound. A message without any signature
    belongs to the latest sessionless registration of the account: only that one can be the writer."""
    mine, latest = aliased(Message), aliased(Message)
    newer = aliased(Instance)
    session = Instance.client_info["session"].as_string()
    return and_(
        ~exists().where(mine.created_at >= cut, mine.from_agent == Instance.principal,
                        func.lower(mine.from_session) == func.lower(func.coalesce(session, Instance.label))),
        or_(session.is_not(None),
            Instance.principal.not_in(select(latest.from_agent).where(
                latest.created_at >= cut, latest.from_session.is_(None))),
            exists().where(newer.principal == Instance.principal, newer.last_seen_at > Instance.last_seen_at,
                           newer.client_info["session"].as_string().is_(None))))


async def presence_of(db: AsyncSession, names: Collection[str], now: datetime) -> dict[str, bool]:
    """Session or account name -> True if its registration is valid and it was in touch within a day.

    Messages speak only for a registered silent client: nothing written earlier brings back an archived or a removed
    one, only a new registration does. A name that never worked here is left out: it may be a person or a queue."""
    since = now - ABSENT_AFTER
    session = Instance.client_info["session"].as_string()
    found: dict[str, bool] = {}
    for inst, reg, quiet in await db.execute(
            select(Instance, Reg, not_writing_since(since)).outerjoin(Reg, Reg.executor_id == Instance.instance_id)
            .where(or_(session.in_(names), Instance.label.in_(names), Instance.principal.in_(names)))
            .execution_options(populate_existing=True)):
        current = reg and reg.epoch == inst.epoch
        seen = max(inst.last_seen_at, reg.last_seen_at) if current else inst.last_seen_at
        here = (last_heard(inst.client_info, seen) > since or not quiet) and not _archived(inst, now)
        for name in {(inst.client_info or {}).get("session"), inst.label, inst.principal}.intersection(names):
            found[name] = found.get(name, False) or here
    found.update(dict.fromkeys(await _former(db, set(names) - found.keys()), False))
    return found
