"""Server-verified CI incident provenance for PM eligibility and estimates."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.full_brief import WRITER
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_estimates import pm_rows
from vera_shared.room.personal import is_personal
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


async def source_holds(db: AsyncSession, cards: Iterable[Task]) -> dict[str, tuple[str, int]]:
    """Candidate PM holds for mark-read. Permission still requires the attempt's journal proof."""
    from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE

    candidates = [card for card in cards if card.created_by == "intake" and card.status == "open"
                  and card.fencing_token == 0 and not card.lease_holder and not card.auto_pickup
                  and card.responsible == card.waiting_decision_owner == PM_WAITING_ASSIGNEE
                  and card.waiting_until is None and card.waiting_reason
                  and not card.depends_on and not card.pending_handoff_to and not card.recovery_hold
                  and not is_personal(card)]
    policies = await pm_rows(db, candidates)
    found = {}
    for card in candidates:
        policy = policies.get((card.room, card.task_id), {})
        source = policy.get("ci_source_task_id")
        if (policy.get("state") == "ready" and policy.get("estimate_pending") is True
                and not policy.get("ci_review") and isinstance(source, str) and source and source != card.task_id
                and card.waiting_reason == card.next_action == policy.get("reason")):
            found[card.task_id] = (source, policy["ci_event_id"])
    return found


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
