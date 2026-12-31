"""Server-verified CI incident provenance for PM eligibility and estimates."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.full_brief import WRITER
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


async def matching_source_hold(db: AsyncSession, card: Task, source: str, proof: Event) -> bool:
    """Only the dashboard's latest active handoff of this exact failure backs the PM hold."""
    action = Event.data["action"].as_string()
    event = await db.scalar(select(Event).where(
        Event.room == card.room, Event.task_id == card.task_id, Event.kind == "metadata_updated",
        Event.source_kind == SERVICE,
        ((Event.agent == WRITER) & (action == "ci_source_hold"))
        | ((Event.agent == "intake") & action.in_(("ci_source_requeue", "ci_source_review"))),
    ).order_by(Event.id.desc()).limit(1))
    return bool(event and event.agent == WRITER and event.id > proof.id and event.text == card.waiting_reason
                and type(event.data.get("ci_event_id")) is int and event.data["ci_event_id"] == proof.id
                and event.data.get("ci_source_task_id") == source)
