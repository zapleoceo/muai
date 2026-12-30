"""Room admission shared by PM and automatic pickup, inside the current task transaction."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine, pm_intake, pm_owner_choice, pm_recovery
from vera_shared.office.dispatch.retry_repo import HUMAN_REOPEN
from vera_shared.office.intake_common import auto_pickup, office_room
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, has_pm_ref
from vera_shared.office.pm_model_fit import is_architecture
from vera_shared.room.answer_requeue import PAUSE_PRIORITY
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.personal import is_personal, private_project
from vera_shared.room.qa import system_repo
from vera_shared.room.stall_scope import jira_tracked
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_refs import MAX_REFS

INBOX_PREFIX = "vera-inbox-"


def new_order(card: Task) -> bool:
    return bool(card.status == "open" and not card.fencing_token and not card.owner and not card.lease_holder
                and not card.holder_session and not card.pending_handoff_to and not card.recovery_hold
                and not card.waiting_decision_owner and not card.waiting_until and not card.last_progress_at
                and card.estimate_hours is None and not card.next_checkpoint_at and card.priority < PAUSE_PRIORITY
                and card.project and card.title and card.created_by != "intake"
                and not is_personal(card) and not private_project(card.project)
                and not is_jira_only(card.project, card.task_id) and not jira_tracked(card.task_id, card.refs)
                and not card.task_id.startswith("help-") and not _unconfirmed_voice(card.refs)
                and not any(r.get("kind") in ("voice_event", "voice_command") for r in card.refs or ()))


async def _inbox_recording(db: AsyncSession, card: Task) -> bool:
    """Dispatcher cards from a talk recording already have their own workflow."""
    if card.created_by != "office_dashboard" or not card.task_id.startswith(INBOX_PREFIX):
        return False
    event_id = card.task_id.removeprefix(INBOX_PREFIX)
    if not event_id.isascii() or not event_id.isdecimal() or len(event_id) > 19:
        return False
    if not any(ref.get("kind") == "event" and ref.get("ref") == event_id for ref in card.refs or ()):
        return False
    ident = int(event_id)
    return 0 < ident < 2**63 and await db.scalar(select(EventRow.source).where(EventRow.id == ident)) == "voice"


async def _addressed(db: AsyncSession, card: Task, proof: int | None) -> bool:
    """Only a recorded reassignment after Room admission may pin a pending order."""
    if not proof or not card.responsible or card.responsible in pm_owner_choice.DISPATCHERS:
        return False
    after = Event.data["after"]["responsible"].as_string()
    latest = await db.scalar(select(after).where(
        Event.room == card.room, Event.task_id == card.task_id, Event.id > proof,
        Event.kind == "metadata_updated", Event.data["before"]["responsible"].as_string() != after,
    ).order_by(Event.id.desc()).limit(1))
    return latest == card.responsible


async def available(db: AsyncSession, card: Task, now: datetime, *, pending: bool,
                    proof: int | None = None) -> bool:
    if not new_order(card) or not auto_pickup() or await pm_owner_choice.owner_assigned(db, card):
        return False
    # An owner can resume a paused order before its first lease, so fencing_token is still zero.
    if not pending and architecture_order(card) and await db.scalar(select(Event.id).where(
            Event.room == card.room, Event.task_id == card.task_id,
            or_(Event.kind.in_((*HUMAN_REOPEN, "resumed", "released", "recovered")),
                and_(Event.kind == "watchdog_action", Event.data["action"].as_string() == "pm_requeue"))
    ).limit(1)):
        return False
    if await db.scalar(select(pm_recovery._taken(card.room, card.task_id, now))):
        return False
    refusal = await check_new_lease(db, card, now, agent=pm_engine.PM, via="next")
    if pending:
        return bool(refusal and refusal.code == "pm_estimate_pending" and not card.auto_pickup
                    and (card.responsible == pm_owner_choice.PM_WAITING_ASSIGNEE or await _addressed(db, card, proof))
                    and card.waiting_reason == MISSING_ESTIMATE)
    return bool(not refusal and card.auto_pickup and not card.waiting_reason
                and card.responsible in pm_owner_choice.PENDING_ASSIGNEES
                and not await _inbox_recording(db, card)
                and len(card.refs or ()) < MAX_REFS and not has_pm_ref(card.task_id, card.refs or ()))


def architecture_order(card: Task) -> bool:
    return bool(system_repo(card.project) and (is_architecture(card.title, card.note)
                                              or is_architecture(None, card.next_action)))


async def requires_brief(card: Task) -> bool:
    return architecture_order(card) or await pm_intake.required(card.project, card.title, card.next_action or "")


async def reserved_for_pm(db: AsyncSession, card: Task, now: datetime) -> bool:
    """Hold only work the PM can actually admit. Do not acquire Studio's lock under a task lock."""
    if (card.room != office_room() or not pm_engine.takes_new() or not card.auto_pickup
            or not architecture_order(card) or not new_order(card)):
        return False
    if await db.scalar(select(Item.id).where(Item.kind == pm_intake.KIND, Item.id == card.task_id)):
        return False
    return await available(db, card, now, pending=False)
