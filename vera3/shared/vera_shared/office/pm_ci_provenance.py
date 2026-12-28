"""Server-verified CI incident provenance for PM eligibility and estimates."""
from __future__ import annotations

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.office.intake_common import office_room
from vera_shared.room.source_kind import SERVICE


def ci_event_valid(task, policy: dict, event: Event | None) -> bool:
    """Only the server's own persisted PM link to a verified CI incident gives this origin a PM policy."""
    return bool(task.created_by == "intake" and task.room == office_room()
                and policy.get("project") == task.project and type(policy.get("ci_event_id")) is int
                and event and event.id == policy["ci_event_id"]
                and (event.room, event.task_id, event.kind, event.agent, event.source_kind)
                == (task.room, task.task_id, "ci_failed", "intake", SERVICE))


async def ci_provenance(db, task, policy: dict) -> bool:
    ident = policy.get("ci_event_id")
    return type(ident) is int and ci_event_valid(task, policy, await db.get(Event, ident))
