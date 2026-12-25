"""Resolve exclusive session labels used for Room message addressing.

`reserved` carries configured agent names so a never-posted agent stays protected.

Only the agent's own labels are read, then each is checked for being taken:
another agent posted from the same session, or another agent is named like it.
Indexes from migration 146 serve all three reads; without them the result is
the same, only slower. No in-memory cache: services must agree on the answer."""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow

log = logging.getLogger(__name__)

# Labels checked per statement; an agent rarely has more.
_CHUNK = 200


async def _hits(s: AsyncSession, labels: Sequence[str],
                probe: Callable[[str], ColumnElement[bool]]) -> set[str]:
    """Labels whose EXISTS probe is true; one statement per chunk, each probe
    stops at the first matching index entry."""
    found: set[str] = set()
    for start in range(0, len(labels), _CHUNK):
        part = labels[start:start + _CHUNK]
        row = (await s.execute(select(*(probe(label).label(f"l{i}")
                                         for i, label in enumerate(part))))).one()
        found.update(label for label, hit in zip(part, row, strict=True) if hit)
    return found


def _shared_session(room: str, agent: str) -> Callable[[str], ColumnElement[bool]]:
    """Another agent posted from this session. `<` and `>` instead of `!=` keep the
    agent condition a range on the index, so the agent's own rows are not read."""
    m = RoomMessageRow

    def probe(label: str) -> ColumnElement[bool]:

        def side(cond: ColumnElement[bool]) -> ColumnElement[bool]:
            return select(m.id).where(m.room == room, m.from_session.is_not(None),
                                      m.from_session == label, cond).exists()
        return or_(side(m.from_agent < agent), side(m.from_agent > agent))
    return probe


def _agent_name(room: str) -> Callable[[str], ColumnElement[bool]]:
    """Some agent posted in this room under this name."""
    m = RoomMessageRow
    return lambda label: select(m.id).where(m.room == room, m.from_agent == label).exists()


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
    candidates = sorted(claimed - taken - {agent})
    taken |= await _hits(s, candidates, _agent_name(room))
    conflicts = await _hits(s, sorted(claimed), _shared_session(room, agent)) | taken
    if conflicts:
        log.warning("Room session labels conflict in %s (%d labels)", room,
                    len(conflicts))
    return claimed - conflicts
