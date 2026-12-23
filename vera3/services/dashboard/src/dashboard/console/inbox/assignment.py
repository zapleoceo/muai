"""The executor that the author of a card named. The dispatcher asks this one first and keeps the name."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import common_pool, pm_access, pm_presence
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.room.personal import is_personal, private_recipient

# A name that nobody has used for a day is a typo or a closed session, not an address.
_KNOWN = timedelta(days=1)


@dataclass(frozen=True)
class Assignee:
    name: str
    principal: str | None = None  # None: the name is not one known account
    ready: bool = False  # False: every session is paused or out of quota


async def _name(db: AsyncSession, task: Task) -> str | None:
    """The dispatcher logs each of its own choices. Any other name in the card was put there by somebody."""
    last = await db.scalar(select(Event.data).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.agent == "office_dashboard", Event.source_kind == "service",
        Event.data["responsible"].as_string().is_not(None)).order_by(Event.id.desc()).limit(1))
    if last and last["responsible"] == task.responsible:
        return last.get("assigned")
    return task.responsible if last or task.created_by != "office_dashboard" else None


def _paused(reg: Reg | None, now: datetime) -> bool:
    return bool(reg and (reg.status == "disabled" or reg.paused_until and reg.paused_until > now
                         or limits_exhausted(reg.quota_state, reg.limits or (), now.replace(tzinfo=UTC))))


async def assignee(db: AsyncSession, task: Task, now: datetime) -> Assignee | None:
    """A session or a whole account. Names of the fixed directory keep their usual route."""
    name = await _name(db, task)
    if not name or name in common_pool.DIRECTORY:
        return None
    session = Instance.client_info["session"].as_string()
    rows = (await db.scalars(select(Instance).where(
        or_(session == name, Instance.label == name, Instance.principal == name),
        Instance.last_seen_at >= now - _KNOWN))).all()
    known = []
    for inst in rows:
        info, reg = inst.client_info or {}, await db.get(Reg, inst.instance_id)
        reg = reg if reg and reg.epoch == inst.epoch and reg.principal == inst.principal else None
        label = info.get("session") or inst.label
        seen = max(inst.last_seen_at, reg.last_seen_at) if reg and reg.last_seen_at else inst.last_seen_at
        if (pm_presence.detached(info, inst.epoch, seen)
                or is_personal(task) and not private_recipient(inst.principal, label)
                or await pm_access.server_barred(db, task.project, inst.principal, inst.instance_id, now)):
            continue
        known.append((label, inst.principal, not _paused(reg, now)))
    found = [entry for entry in known if entry[0] == name] or [entry for entry in known if entry[1] == name]
    accounts = {principal for _, principal, _ in found}
    if len(accounts) != 1:
        return Assignee(name)
    return Assignee(name, accounts.pop(), any(ready for *_, ready in found))


def barred_author(chosen: Assignee | None, task: Task) -> str | None:
    """The author's account when the card names somebody else. It must not get the card back as a replacement."""
    return task.created_by if chosen and chosen.principal and chosen.principal != task.created_by else None
