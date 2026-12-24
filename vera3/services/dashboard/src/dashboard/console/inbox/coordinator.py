"""Address checks to a coordinator that is listening now, not to a fixed session name."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_models
from vera_shared.office.dispatcher_names import (
    DISPATCHER,
    LEGACY_DISPATCHER,
    SERVER_DISPATCHER,
)
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_presence import pool_ready
from vera_shared.office.registry import registry_repo

from dashboard.console.inbox import selection

RECIPIENT = "dot"
# Server_Dispatcher is a queue. Nobody reads a message addressed to it.
_NAMES = [name for name in dict.fromkeys((selection.PM, DISPATCHER, LEGACY_DISPATCHER)) if name != SERVER_DISPATCHER]


class Pick(NamedTuple):
    name: str
    live: bool
    recipient: str = RECIPIENT
    # The name for the card itself. A stand-in only answers the message.
    owner: str = selection.PM


async def _offered(db: AsyncSession, now: datetime, profiles: dict[str, tuple[str, str, str]],
                   ) -> set[tuple[str, str]]:
    """Sessions of Duet and DOT that may stand in: DOT by its name, others only if their poll asks for shared work."""
    found = {}
    for inst in await db.scalars(select(Instance).where(Instance.instance_id.in_(list(profiles)))):
        principal, label, _ = profiles[inst.instance_id]
        if pm_models.private_recipient(principal, label):
            found[label, principal] = label == "DOT" or pool_ready(
                inst.client_info or {}, inst.epoch, office_room(), now)
    return {key for key, offered in found.items() if offered}


async def choose(db: AsyncSession, now: datetime, first: str) -> Pick:
    """The preferred coordinator if it listens, else another one, else DOT or a Duet session ready for shared work.

    Without any listener it is the usual name with live=False."""
    names = sorted(_NAMES, key=lambda name: name != first)
    registrations = {reg.executor_id: reg for reg in await registry_repo.current_executors(db)}
    profiles = await pm_models.profiles(db, now)
    live = await selection._listeners(db, office_room(), now, profiles, registrations)
    for name in names:
        if (name, RECIPIENT) in live:
            return Pick(name, True, owner=name)
    offered = await _offered(db, now, profiles) if live else set()
    stand_ins = {key: at for key, at in live.items() if key in offered}
    if stand_ins:
        name, principal = max(stand_ins, key=lambda key: (stand_ins[key], key))
        return Pick(name, True, principal, names[0])
    return Pick(names[0], False, owner=names[0])
