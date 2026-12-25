"""Resolve exclusive session labels used for Room message addressing.

`reserved` carries configured agent names so a never-posted agent stays protected.

Only the agent's own labels are read, then each is checked for being taken:
another agent posted from the same session, or another agent is named like it.
Each check is one query for the whole list: an agent may have hundreds of labels.
Indexes from migration 146 serve all three reads; without them the result is
the same, only slower. No in-memory cache: services must agree on the answer."""
from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow

log = logging.getLogger(__name__)


async def _shared_sessions(s: AsyncSession, room: str, agent: str, labels: set[str]) -> set[str]:
    """Labels another agent also posted from."""
    m = RoomMessageRow
    return set((await s.execute(select(m.from_session).where(
        m.room == room, m.from_agent != agent, m.from_session.in_(sorted(labels)),
        m.from_session.is_not(None),  # names the condition of the partial index
    ).distinct())).scalars().all())


async def _agent_names(s: AsyncSession, room: str, labels: set[str]) -> set[str]:
    """Labels under which some agent posted in this room."""
    m = RoomMessageRow
    return set((await s.execute(select(m.from_agent).where(
        m.room == room, m.from_agent.in_(sorted(labels)),
    ).distinct())).scalars().all())


async def _exclusive_labels(s: AsyncSession, room: str, agent: str,
                            reserved: Iterable[str] = ()) -> set[str]:
    m = RoomMessageRow
    claimed = set((await s.execute(select(m.from_session).where(
        m.room == room, m.from_agent == agent, m.from_session.is_not(None),
    ).distinct())).scalars().all())
    if not claimed:
        return set()
    taken = (claimed & set(reserved)) - {agent}
    # Own name is never taken by the agent itself; reserved needs no lookup.
    if candidates := claimed - taken - {agent}:
        taken |= await _agent_names(s, room, candidates)
    conflicts = await _shared_sessions(s, room, agent, claimed) | taken
    if conflicts:
        log.warning("Room session labels conflict in %s (%d labels)", room,
                    len(conflicts))
    return claimed - conflicts
