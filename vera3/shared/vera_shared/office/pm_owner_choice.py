"""Read the PM policy and identify assignments made by the owner."""
from __future__ import annotations

from sqlalchemy import select

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.room.task_fields import ASSIGNED

CHOOSING = "ТЗ готово, ждёт исполнителя"
ISSUED = "ТЗ выдано"

async def policy_for(db, task) -> dict | None:
    if getattr(task, "created_by", None) != "office_dashboard" or task.room != office_room():
        return None
    item = await db.get(Item, ("office_pm", task.task_id))
    if not item or not item.body.get("models"):
        return None
    # New PM cards are linked by the server key. Editing task refs cannot drop access checks.
    if "access_required" not in item.body and not any(
            isinstance(ref, dict) and ref.get("ref") == "office_pm:" + task.task_id
            for ref in task.refs or []):
        return None
    if await owner_assigned(db, task):
        return {**item.body, "manual": task.responsible}
    return item.body


async def owner_assigned(db, task) -> bool:
    """Identify a human assignment without using the coordinator label as authorization."""
    if not task.responsible:
        return False
    last = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.data["after"]["responsible"].as_string().is_not(None)
    ).order_by(Event.id.desc()).limit(1))
    if (last and last.source_kind == "human"
            and task.responsible == last.data["after"]["responsible"]
            and last.data.get("before", {}).get("responsible") != task.responsible):
        return True
    if task.waiting_reason == ASSIGNED:
        return True
    initial = await db.scalar(select(Event.data["assigned_to"].as_string()).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "created"
    ).order_by(Event.id).limit(1))
    return initial == task.responsible


async def owner_chose_other(db, task, instance_id: str) -> bool:
    """The owner has named the executor, and this session does not belong to it."""
    if task.responsible in DISPATCHERS or not await owner_assigned(db, task):
        return False
    inst = await db.get(Instance, instance_id)
    return not inst or task.responsible not in (
        (inst.client_info or {}).get("session") or inst.label, inst.principal)
