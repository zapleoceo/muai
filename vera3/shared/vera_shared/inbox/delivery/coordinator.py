"""Address checks to a coordinator that is listening now, not to a fixed session name."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import selection
from vera_shared.office import pm_executor_profiles, pm_reach
from vera_shared.office.absence import presence_of
from vera_shared.office.dispatcher_names import (
    DISPATCHER,
    LEGACY_DISPATCHER,
    SERVER_DISPATCHER,
)
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_presence import pool_ready
from vera_shared.office.registry import registry_repo
from vera_shared.room import personal

RECIPIENT = "dot"
# Server_Dispatcher is a queue. Nobody reads a message addressed to it.
_NAMES = [name for name in dict.fromkeys((selection.PM, DISPATCHER, LEGACY_DISPATCHER)) if name != SERVER_DISPATCHER]
# Who answers for the coordinators when all of them are gone: the DOT session, then the account of Duet.
_RESERVE = {"DOT": RECIPIENT, "claude-duet": "claude-duet"}


class Pick(NamedTuple):
    name: str
    live: bool
    recipient: str = RECIPIENT
    # The name for the card itself. A stand-in only answers the message, unless every coordinator is gone.
    owner: str = selection.PM


async def _offered(db: AsyncSession, now: datetime, profiles: dict[str, tuple[str, str, str]],
                   ) -> set[tuple[str, str]]:
    """Sessions of Duet and DOT that may stand in: DOT by its name, others only if their poll asks for shared work."""
    found = {}
    for inst in await db.scalars(select(Instance).where(Instance.instance_id.in_(list(profiles)))):
        principal, label, _ = profiles[inst.instance_id]
        if personal.private_recipient(principal, label):
            found[label, principal] = label == "DOT" or pool_ready(
                inst.client_info or {}, inst.epoch, office_room(), now)
    return {key for key, offered in found.items() if offered}


async def choose(db: AsyncSession, now: datetime, first: str) -> Pick:
    """The preferred coordinator if it listens, else another one, else DOT or a Duet session ready for shared work.

    Without any listener it is the usual name with live=False. A coordinator that is archived or silent for a day
    is never named: DOT or Duet replaces it. If they are gone too, the names are empty and nobody is written to."""
    names = sorted(_NAMES, key=lambda name: name != first)
    registrations = {reg.executor_id: reg for reg in await registry_repo.current_executors(db)}
    profiles = await pm_executor_profiles.profiles(db, now)
    live = await pm_reach.listeners(db, office_room(), now, profiles, registrations)
    for name in names:
        if (name, RECIPIENT) in live:
            return Pick(name, True, owner=name)
    here = await presence_of(db, [*names, *_RESERVE], now)
    present = [name for name in names if here.get(name, True)]
    offered = await _offered(db, now, profiles) if live else set()
    stand_ins = {key: at for key, at in live.items() if key in offered}
    if stand_ins:
        name, principal = max(stand_ins, key=lambda key: (stand_ins[key], key))
        return Pick(name, True, principal, present[0] if present else name)
    if present:
        return Pick(present[0], False, owner=present[0])
    reserve = next((name for name in _RESERVE if here.get(name)), "")
    return Pick(reserve, False, _RESERVE.get(reserve, ""), reserve)
