"""The executor that the author of a card named. The dispatcher asks this one first and keeps the name."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import common_pool, fitness, pm_access, pm_presence
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.office.pick import reserve
from vera_shared.room.personal import is_personal, private_recipient

# A name that nobody has used for a day is a typo or a closed session, not an address.
_KNOWN = timedelta(days=1)
# The same window as in pm_executor_profiles.profiles. A session that listens to Room may be silent for longer.
_FRESH = timedelta(minutes=15)


@dataclass(frozen=True)
class Assignee:
    """One session of the named executor. Without an instance nobody can be asked now, the card waits."""
    name: str
    principal: str | None = None  # None: the name is not one known account
    instance: str | None = None
    epoch: int | None = None
    session: str | None = None
    missing: str = ""  # what no session of this executor proves

    @property
    def ready(self) -> bool:
        return self.instance is not None

    @property
    def ticket(self) -> dict[str, object]:
        return {"instance": self.instance, "epoch": self.epoch}


@dataclass(frozen=True)
class _Session:
    inst: Instance
    label: str | None
    rank: tuple[bool, datetime]
    free: bool
    lacking: fitness.Needs


async def _name(db: AsyncSession, task: Task) -> str | None:
    """The dispatcher logs each of its own choices. Any other name in the card was put there by somebody."""
    last = await db.scalar(select(Event.data).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.agent == "office_dashboard", Event.source_kind == "service",
        Event.data["responsible"].as_string().is_not(None)).order_by(Event.id.desc()).limit(1))
    if last and last["responsible"] == task.responsible:
        return last.get("assigned")
    return task.responsible if last or task.created_by != "office_dashboard" else None


def _paused(reg: Reg | None, now: datetime, percent: float) -> bool:
    return bool(reg and (reg.status == "disabled" or reg.paused_until and reg.paused_until > now
                         or reserve.below(reg, now, percent)))


@dataclass(frozen=True)
class _Alive:
    inst: Instance
    reg: Reg | None
    label: str | None
    heard: bool
    seen: datetime


async def _alive(db: AsyncSession, task: Task, name: str, now: datetime) -> list[_Alive]:
    """Sessions under the name that may hold the card, before the access check of server executors."""
    session = Instance.client_info["session"].as_string()
    rows = (await db.scalars(select(Instance).where(
        or_(session == name, Instance.label == name, Instance.principal == name),
        Instance.last_seen_at >= now - _KNOWN))).all()
    found = []
    for inst in rows:
        info, reg = inst.client_info or {}, await db.get(Reg, inst.instance_id)
        reg = reg if reg and reg.epoch == inst.epoch and reg.principal == inst.principal else None
        label = info.get("session") or inst.label
        seen = max(inst.last_seen_at, reg.last_seen_at) if reg and reg.last_seen_at else inst.last_seen_at
        if (pm_presence.detached(info, inst.epoch, seen, now)
                or is_personal(task) and not private_recipient(inst.principal, label)
                or label == name and name in common_pool.DIRECTORY and not common_pool.in_directory(inst.principal, label)):
            continue
        heard = pm_presence.listening_at(info, inst.epoch, office_room(), now) is not None
        found.append(_Alive(inst, reg, label, heard, seen))
    return found


async def _sessions(db: AsyncSession, task: Task, name: str, now: datetime, needs: fitness.Needs) -> list[_Session]:
    known = []
    percent = (await reserve.current(db)).percent
    for entry in await _alive(db, task, name, now):
        inst, heard, seen = entry.inst, entry.heard, entry.seen
        if await pm_access.server_barred(db, task.project, inst.principal, inst.instance_id, now):
            continue
        known.append(_Session(inst, entry.label, (heard, seen),
                              not _paused(entry.reg, now, percent) and (heard or seen >= now - _FRESH),
                              await fitness.missing(db, inst.instance_id, needs)))
    return [entry for entry in known if entry.label == name] or [entry for entry in known if entry.inst.principal == name]


async def denied(db: AsyncSession, task: Task, now: datetime) -> str:
    """The named executor is on line, but no session of it is admitted to the card's project.

    Only the text changes. The sessions stay barred, and the project list comes from the grants in force."""
    name = await _name(db, task)
    if not name or name in DISPATCHERS:
        return ""
    online = [entry for entry in await _alive(db, task, name, now) if entry.heard or entry.seen >= now - _FRESH]
    named = [entry for entry in online if entry.label == name] or [
        entry for entry in online if entry.inst.principal == name]
    if not named:
        return ""
    projects: set[str] = set()
    for entry in named:
        if not await pm_access.server_barred(db, task.project, entry.inst.principal, entry.inst.instance_id, now):
            return ""
        projects.update(await pm_access.granted_projects(db, entry.inst.instance_id, now))
    listed = ", ".join(sorted(projects)) or "нет действующих допусков"
    return f"У {name} нет доступа к проекту {task.project or '(без проекта)'}. Его проекты: {listed}."


async def assignee(db: AsyncSession, task: Task, now: datetime, needs: fitness.Needs) -> Assignee | None:
    """A session or a whole account. A name of the fixed directory keeps its usual route while the card needs nothing."""
    name = await _name(db, task)
    if not name or name in DISPATCHERS or name in common_pool.DIRECTORY and not needs:
        return None
    found = await _sessions(db, task, name, now, needs)
    able = [entry for entry in found if not entry.lacking]
    ready = [entry for entry in able if entry.free]
    accounts = {entry.inst.principal for entry in ready or able or found}
    if not accounts or len(accounts) > 1 and name not in common_pool.DIRECTORY:
        return Assignee(name)
    best = max(ready or able or found, key=lambda entry: entry.rank)
    if not ready:
        return Assignee(name, best.inst.principal, missing=best.lacking.names)
    return Assignee(name, best.inst.principal, best.inst.instance_id, best.inst.epoch, best.label)


async def unproven(db: AsyncSession, task: Task, now: datetime, needs: fitness.Needs) -> str:
    """What no session of the executor in the card proves. An executor without a passport proves nothing."""
    found = await _sessions(db, task, task.responsible or "", now, needs)
    if any(not entry.lacking for entry in found):
        return ""
    return (max(found, key=lambda entry: entry.rank).lacking if found else needs).names


def barred_author(chosen: Assignee | None, task: Task) -> str | None:
    """The author's account when the card names somebody else. It must not get the card back as a replacement."""
    return task.created_by if chosen and chosen.principal and chosen.principal != task.created_by else None
