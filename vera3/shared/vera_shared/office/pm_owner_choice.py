"""Read the PM policy and identify assignments made by the owner."""
from __future__ import annotations

from sqlalchemy import select

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.dispatcher_names import DISPATCHERS, SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_ci_provenance import ci_provenance
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.personal import is_personal
from vera_shared.room.review_guard import verification_current
from vera_shared.room.task_fields import ASSIGNED

CHOOSING = "ТЗ готово, ждёт исполнителя"
ISSUED = "ТЗ выдано"
UNPREPARED = "Исходное поручение в общем пуле, контекст уточнит исполнитель"
# A prepared brief stays with the PM role until an executor is chosen.
PM_WAITING_ASSIGNEE = "PM"
PM_WAITING_PICK = "PM подбирает исполнителя для готового ТЗ."
PENDING_ASSIGNEES = (None, PM_WAITING_ASSIGNEE, SERVER_DISPATCHER)


def awaits_pick(task, policy: dict | None) -> bool:
    """Pending selection is a server-recorded PM state, never a session permission."""
    return bool(task.auto_pickup and task.responsible in PENDING_ASSIGNEES
                and policy and "access_required" in policy and policy.get("stage") in (CHOOSING, ISSUED)
                and not is_personal(task) and not is_self_pickup(task.project)
                and not policy.get("manual"))


def selected_target(task, policy: dict) -> tuple[str, str] | None:
    """A verified older named assignment remains addressed until it is rebound."""
    principal, label = policy.get("executor_principal"), policy.get("responsible")
    if (task.auto_pickup and principal and label and label == task.responsible
            and "access_required" in policy and policy.get("stage") in (CHOOSING, ISSUED)
            and not policy.get("manual") and not is_personal(task) and not is_self_pickup(task.project)):
        return principal, label
    return None


async def executor_binding(db, instance_id: str | None, epoch: int | None, principal: str) -> dict | None:
    """Check the generation we ranked. A reconnect needs a new selection."""
    if not instance_id or epoch is None:
        return None
    inst = await db.get(Instance, instance_id, populate_existing=True)
    if not inst or inst.epoch != epoch or inst.principal != principal:
        return None
    return {"executor_instance": instance_id, "executor_epoch": epoch}


async def room_provenance(db, task, policy: dict) -> bool:
    """Only the Room admission transaction can bind an existing task to PM."""
    ident = policy.get("room_event_id")
    if type(ident) is not int or task.created_by == "intake" or task.room != office_room():
        return False
    proof = await db.get(Event, ident)
    return bool(proof and (proof.room, proof.task_id, proof.kind, proof.agent, proof.source_kind)
                == (task.room, task.task_id, "metadata_updated", "office_dashboard", "service")
                and (proof.data or {}).get("action") == "pm_room_preparation"
                and proof.data.get("project") == policy.get("project") == task.project)


async def policy_for(db, task) -> dict | None:
    origin = getattr(task, "created_by", None)
    if task.room != office_room():
        return None
    item = await db.get(Item, ("office_pm", task.task_id))
    if not item or ("access_required" not in item.body and not item.body.get("models")):
        return None
    if ((origin not in ("office_dashboard", "intake") or "room_event_id" in item.body)
            and not await room_provenance(db, task, item.body)):
        return None
    if origin == "intake" and not await ci_provenance(db, task, item.body):
        return None
    # New PM cards are linked by the server key. Editing task refs cannot drop access checks.
    if "access_required" not in item.body and not any(
            isinstance(ref, dict) and ref.get("ref") == "office_pm:" + task.task_id
            for ref in task.refs or []):
        return None
    if await owner_assigned(db, task):
        return {**item.body, "manual": task.responsible}
    goal = item.body.get("post_release_verification_goal")
    if goal and await db.scalar(select(verification_current(task.room, task.task_id))):
        return {**item.body, "goal": goal}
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
