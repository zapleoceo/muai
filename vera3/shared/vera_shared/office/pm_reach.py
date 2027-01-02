"""Whether PM can deliver a card through an admitted registered session."""
from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Registration
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office import common_pool, open_pool, pm_access, pm_presence
from vera_shared.office.pick import reserve
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.office.registry import registry_repo
from vera_shared.room.personal import private_recipient

#: They hand cards out and get none from the choice itself.
COORDINATORS = frozenset({"PM_Astra_Acer", "PM_Astra_Cloud"})
Profile = tuple[str, str, str | None]  # principal, session, declared model, see pm_executor_profiles.profiles
PROJECTS = {"vera": "Vera", "muai": "Vera", "office": "Office", "aibroker": "AIbroker",
            "veranda": "Veranda", "sim": "SIM"}
SPECIALTIES = {
    "Vera": (("Acer_VeraAudio", r"голос|аудио|audio|voice"),
             ("Acer_Inbox", r"коннектор|подключени|connector"),
             ("Acer_Panel", r"пульт|панел|интерфейс|dashboard")),
    "Office": (("Acer_Inbox", r"входящ|inbox"),),
}


def project_name(project: str | None) -> str:
    """One name for every spelling, so "muai" and "vera" find the sessions of Vera."""
    return PROJECTS.get(inbox_project_key(project) or "", project or "")


def specialists(project: str | None, goal: str) -> list[str]:
    return [name for name, pattern in SPECIALTIES.get(project_name(project), ()) if re.search(pattern, goal, re.I)]


def watchers(project: str | None, goal: str) -> set[str]:
    """Known sessions that watch this project. DOT works in every one."""
    named = project_name(project)
    return {*specialists(project, goal), "DOT", *(["Acer_" + named] if named in PROJECTS.values() else [])}


def _ready_expired(reg: Registration, now: datetime) -> bool:
    return reg.status in {"ready", "busy"} and (not reg.ready_until or reg.ready_until <= now)


def _name(principal: str, label: str) -> tuple[str, str]:
    """DOT works under two accounts. One session in each is not a duplicate."""
    name = label.casefold()
    return name, principal if name == "dot" and common_pool.in_directory(principal, "DOT") else ""


async def _bearers(db: AsyncSession, profiles: dict[str, Profile]) -> frozenset[str]:
    """The record that stands for each name. Two records with a declared model are two sessions: nobody is chosen.

    A record without a model is a trace of an entry (`room_instance_hello`), not one more session: it gives way to
    the one with a model, and of several such records the freshest stands."""
    groups: dict[tuple[str, str], list[str]] = {}
    for ident, (principal, label, _) in profiles.items():
        groups.setdefault(_name(principal, label), []).append(ident)
    found, blank = set(), []
    for idents in groups.values():
        declared = [ident for ident in idents if profiles[ident][2]]
        if len(declared or idents) == 1:
            found.update(declared or idents)
        elif not declared:
            blank.append(idents)
    if blank:
        rows = await db.execute(select(Instance.instance_id, Instance.last_seen_at).where(
            Instance.instance_id.in_([ident for idents in blank for ident in idents])))
        at = {row.instance_id: row.last_seen_at for row in rows}
        found.update(max(idents, key=lambda ident: (at[ident], ident)) for idents in blank)
    return frozenset(found)


async def listeners(db, room: str, now: datetime, profiles: dict,
                    registrations: dict[str, Registration]) -> dict[tuple[str, str], datetime]:
    """Do not infer listening from a registration, passport update or task write.

    An expired v2 probe does not refute a live Room poll."""
    if not profiles:
        return {}
    bearers = await _bearers(db, profiles)
    found = {}
    for inst in await db.scalars(select(Instance).where(Instance.instance_id.in_(list(profiles)))):
        principal, label, _ = profiles[inst.instance_id]
        if inst.instance_id not in bearers or inst.principal != principal:
            continue
        reg = registrations.get(inst.instance_id)
        if reg and (reg.principal != principal or reg.paused_until and reg.paused_until > now
                    or limits_exhausted(reg.quota_state, reg.limits or (), now.replace(tzinfo=UTC))):
            continue
        at = pm_presence.listening_at(inst.client_info or {}, inst.epoch, room, now)
        if at:
            found[label, principal] = at
    return found


class Way(NamedTuple):
    """How the card reaches the session. own: the project's own executor, pooled: through the common pool."""
    own: bool
    pooled: bool
    seen_at: datetime


@dataclass(frozen=True)
class Reach:
    """What is known about the live sessions at the moment of the choice, for one card."""
    now: datetime
    project: str | None
    private: bool
    pool: bool  # the common pool may take the card
    profiles: dict[str, Profile]
    registrations: dict[str, Registration]
    seen: dict[tuple[str, str], datetime]
    listening: dict[tuple[str, str], datetime]
    declined: frozenset[str]
    bearers: frozenset[str]  # see `_bearers`
    reserve: float  # the threshold of `pick.reserve`: a card is new work

    async def way(self, db: AsyncSession, ident: str, *, fixed: Collection[str] = (), manual: bool = False,
                  standby: bool = False) -> Way | None:
        """None: the card is not sent to this session. Its load, quota and passport are other questions.

        fixed: the sessions that watch this project. manual: the owner named it. standby: only the pool is asked."""
        principal, label, _ = self.profiles[ident]
        at = self.seen.get((label, principal))
        if (not at or ident in self.declined or ident not in self.bearers
                or not re.fullmatch(r"[\w.-]{1,128}", label) or label in COORDINATORS
                or label in common_pool.DIRECTORY and not common_pool.in_directory(principal, label)):
            return None
        heard = (label, principal) in self.listening
        # The mark does not choose the account. It only asks for a live Room poll, a message is not enough.
        if (self.private and not heard
                or await pm_access.server_barred(db, self.project, principal, ident, self.now)):
            return None
        # A watcher of another project has its own cards. It is not an extra executor of this one.
        own = ((label in fixed or label not in common_pool.DIRECTORY)
               and await common_pool.own_executor(db, self.project, ident, self.now))
        keeper = self.private and private_recipient(principal, label)  # DOT and Duet are asked before the pool
        pooled = not keeper and (standby or not (own or manual or label in fixed))
        # Nobody watches Room for a session outside the fixed directory. A recent message
        # does not prove that it will see a pickup request.
        if own and not heard and not manual and label not in fixed:
            return None
        if pooled and (not self.pool or not heard
                       or not open_pool.admits(await db.get(Instance, ident), label, self.now)):
            return None
        reg = self.registrations.get(ident)
        if reg and (reg.principal != principal or reg.paused_until and reg.paused_until > self.now
                    or _ready_expired(reg, self.now) and not heard
                    or reserve.below(reg, self.now, self.reserve)):
            return None
        return Way(own, pooled, at)


async def look(db: AsyncSession, room: str, now: datetime, project: str | None, profiles: dict[str, Profile], *,
               task_id: str | None, private: bool, pool: bool) -> Reach:
    declined: set[str] = set()
    if task_id:
        declined = set(await db.scalars(select(Offer.executor_id).where(
            Offer.room == room, Offer.task_id == task_id, Offer.state == "declined")))
    seen = {(session, principal): at for session, principal, at in await db.execute(
        select(Message.from_session, Message.from_agent, func.max(Message.created_at)).where(
            Message.room == room, Message.created_at.between(now - timedelta(minutes=15), now),
            Message.from_session.is_not(None)).group_by(Message.from_session, Message.from_agent))}
    registrations = {x.executor_id: x for x in await registry_repo.current_executors(db)}
    listening = await listeners(db, room, now, profiles, registrations)
    for key, at in listening.items():
        seen[key] = max(at, seen.get(key, at))
    return Reach(now, project, private, pool, profiles, registrations, seen, listening, frozenset(declined),
                 await _bearers(db, profiles), (await reserve.current(db)).percent)


async def short_names(db: AsyncSession, now: datetime, profiles: dict[str, Profile],
                      registrations: dict[str, Registration]) -> set[tuple[str, str]]:
    """(casefolded session name, principal) whose quota forbids new work and no other session under it has enough.

    A record without measurements, for example a bare trace of an entry, does not outweigh a measured low one."""
    percent = (await reserve.current(db)).percent
    short, able = set(), set()
    for ident, (principal, label, _) in profiles.items():
        reg = registrations.get(ident)
        if reg and reg.principal == principal and reserve.below(reg, now, percent):
            short.add((label.casefold(), principal))
        elif reg and reg.principal == principal and reg.limits:
            able.add((label.casefold(), principal))
    return short - able
