"""Constrain explicit machine requests from Office intake to owner-bound workspaces."""
from __future__ import annotations

import re
from datetime import UTC

from sqlalchemy import select

from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_access, pm_presence
from vera_shared.office.intake_common import office_room
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.office.routing.project_key import project_key_or_none

_DEVICE = re.compile(
    r"\bна\s+(?:ноутбуке|компьютере|устройстве|машине|ПК)\s+(acer|asus)\b(?![-.]\w)"  # noqa: RUF001
    r"|(?:^|[;\n])\s*(?:device|machine|устройство|компьютер)\s*[:=]\s*"
    r"([a-z0-9][a-z0-9._-]{0,127})\b(?=[.;,\s]|$)", re.I)


async def requested_machine(db, task):
    if (not getattr(task, "auto_pickup", False) or task.project != "Vera"
            or task.room != office_room()):
        return None
    names = {(m[1] or m[2]).casefold() for text in (task.title, task.next_action) if text
             for m in _DEVICE.finditer(text)}
    if not names or not await db.get(RoomTaskOriginRow, (task.room, task.task_id)):
        return None
    # Manual work and PM policies already have their own destination and admission rules.
    from vera_shared.office import pm_models
    if await pm_models.owner_assigned(db, task) or await pm_models.policy_for(db, task):
        return None
    return names.pop() if len(names) == 1 else "?"


async def machine_access(db, task, machine, ident, epoch, label, now):
    key = project_key_or_none(task.project)
    proof = await db.get(Proof, (task.room, ident, key))
    if (not proof or not proof.workspace_id or not await pm_access.can_execute(
            db, task.project, ident, now, trusted=True, workspace_id=proof.workspace_id)):
        return False
    # can_execute refreshes and locks the executor and proof. Compare the locked values.
    reg = await db.get(OfficeExecutorRow, ident)
    inst = await db.get(Instance, ident, populate_existing=True)
    if (not inst or not reg or reg.epoch != epoch or inst.epoch != epoch
            or reg.machine.casefold() != machine or machine == "?"
            or (reg.paused_until and reg.paused_until > now)
            or (reg.status in {"ready", "busy"} and (not reg.ready_until or reg.ready_until <= now))
            or limits_exhausted(reg.quota_state, reg.limits or (), now.replace(tzinfo=UTC))):
        return False
    info = inst.client_info or {}
    return bool(info.get("session") == label
                and not pm_presence.detached(info, epoch, max(inst.last_seen_at, reg.last_seen_at))
                and pm_presence.listening_at(info, epoch, task.room, now))


async def current_binding(db, task):
    return await db.scalar(select(Event.data).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.agent == "office_dashboard",
        Event.source_kind == "service", Event.kind == "metadata_updated",
        Event.data["device_route"].as_string().is_not(None)).order_by(Event.id.desc()).limit(1))
