"""Address checks to a coordinator that is listening now, not to a fixed session name."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.office import pm_models
from vera_shared.office.dispatcher_names import (
    DISPATCHER,
    LEGACY_DISPATCHER,
    SERVER_DISPATCHER,
)
from vera_shared.office.intake_common import office_room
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


async def choose(db: AsyncSession, now: datetime, first: str) -> Pick:
    """The preferred coordinator if it listens, else another one, else a listening Duet or DOT.

    Without any listener it is the usual name with live=False."""
    names = sorted(_NAMES, key=lambda name: name != first)
    registrations = {reg.executor_id: reg for reg in await registry_repo.current_executors(db)}
    live = await selection._listeners(
        db, office_room(), now, await pm_models.profiles(db, now), registrations)
    for name in names:
        if (name, RECIPIENT) in live:
            return Pick(name, True, owner=name)
    stand_ins = {key: at for key, at in live.items() if pm_models.private_recipient(key[1], key[0])}
    if stand_ins:
        name, principal = max(stand_ins, key=lambda key: (stand_ins[key], key))
        return Pick(name, True, principal, names[0])
    return Pick(names[0], False, owner=names[0])
