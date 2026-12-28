"""Admit new Room development orders into the same PM queue as Studio and inbox."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine, pm_intake, pm_owner_choice, pm_recovery
from vera_shared.office.intake_common import auto_pickup, office_room
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, PREPARATION, has_pm_ref
from vera_shared.room.answer_requeue import PAUSE_PRIORITY
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.personal import is_personal, private_project
from vera_shared.room.stall_scope import jira_tracked
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_refs import MAX_REFS
from vera_shared.timeutil import utc_naive_now

from dashboard import pm_sweep
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)

INBOX_PREFIX = "vera-inbox-"


def _new(card: Task) -> bool:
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


async def available(db: AsyncSession, card: Task, now: datetime, *, pending: bool) -> bool:
    if not _new(card) or not auto_pickup() or await pm_owner_choice.owner_assigned(db, card):
        return False
    if await db.scalar(select(pm_recovery._taken(card.room, card.task_id, now))):
        return False
    refusal = await check_new_lease(db, card, now, agent=pm_engine.PM, via="next")
    if pending:
        return bool(refusal and refusal.code == "pm_estimate_pending" and not card.auto_pickup
                    and card.responsible == pm_owner_choice.PM_WAITING_ASSIGNEE
                    and card.waiting_reason == MISSING_ESTIMATE)
    return bool(not refusal and card.auto_pickup and not card.waiting_reason
                and card.responsible in pm_owner_choice.PENDING_ASSIGNEES
                and not await _inbox_recording(db, card)
                and len(card.refs or ()) < MAX_REFS and not has_pm_ref(card.task_id, card.refs or ()))


async def pending_admission(card: Task) -> bool:
    """A skipped row still belongs to admission. A reminder must not change its eligibility."""
    try:
        if not (card.auto_pickup and pm_engine.takes_new() and auto_pickup() and _new(card)
                and card.responsible in pm_owner_choice.PENDING_ASSIGNEES
                and not card.waiting_reason and len(card.refs or ()) < MAX_REFS
                and not has_pm_ref(card.task_id, card.refs or ())):
            return False
        async with st._use() as db:
            if await _inbox_recording(db, card):
                return False
        return await pm_intake.required(card.project, card.title, card.next_action or "")
    except Exception as exc:
        log.warning("Room PM admission check deferred (%s)", type(exc).__name__)
        return True


def _draft(card: Task, proof: int, at: str, attempts: int) -> dict:
    return {"project": card.project, "title": card.title, "goal": card.next_action or card.title,
            "event_id": None, "room_event_id": proof, "trusted": False, "by_owner": False,
            "department_owner": pm_engine.PM, "priority": card.priority, "at": at,
            "attempts": attempts, "sources": [], "state": "queued", "stage": PREPARATION,
            "estimate_pending": True, "responsible": card.responsible, "reason": MISSING_ESTIMATE}


async def current(db: AsyncSession, card: Task | None, live: dict, *, refresh_locked: bool = False) -> bool:
    if (not card or live.get("manual") or not await pm_owner_choice.room_provenance(db, card, live)
            or not await available(db, card, utc_naive_now(), pending=True)):
        return False
    if card.title == live["title"] and (card.next_action or card.title) == live["goal"]:
        return True
    if refresh_locked:
        # Studio and the Room row are locked. A new event key fences off the old Broker response.
        await st.put(pm_intake.KIND, card.task_id,
                     _draft(card, live["room_event_id"], live["at"], live["attempts"] + 1))
    return False


async def _start(key: str, now: datetime) -> bool:
    async with st.atomic(), st._use() as db:
        if not pm_engine.takes_new() or await st.find(pm_intake.KIND, key):
            return False
        card = await db.get(Task, (office_room(), key), with_for_update={"skip_locked": True}, populate_existing=True)
        if not card or not _new(card) or not await pm_intake.required(card.project, card.title, card.next_action or ""):
            return False
        if not await available(db, card, now, pending=False):
            return False
        card.auto_pickup, card.responsible = False, pm_owner_choice.PM_WAITING_ASSIGNEE
        card.waiting_reason, card.updated_at = MISSING_ESTIMATE, now
        card.refs = [*(card.refs or ()), {"kind": "source", "ref": "office_pm:" + key}]
        proof = await record_event(db, room=card.room, task_id=key, agent="office_dashboard",
            kind="metadata_updated", source_kind="service", at=now, text=MISSING_ESTIMATE,
            data={"action": "pm_room_preparation", "estimate_pending": True, "project": card.project})
        # An existing Room id must never be merged into a second card with a matching goal.
        await st.put(pm_intake.KIND, key, _draft(card, proof.id, st.clock(), 0))
        return True


async def start(now: datetime) -> list[str]:
    """No model calls. Each eligible id commits independently, with a locked recheck."""
    if not pm_engine.takes_new() or not auto_pickup():
        return []
    async with st._use() as db:
        keys = list(await db.scalars(select(Task.task_id).where(
            Task.room == office_room(), Task.status == "open", Task.auto_pickup.is_(True),
            Task.fencing_token == 0, Task.lease_holder.is_(None), Task.personal.is_not(True),
            ~exists().where(Item.kind == pm_intake.KIND, Item.id == Task.task_id),
        ).order_by(Task.created_at, Task.task_id)))
    started = []
    for key in pm_sweep.rotate("first_pass", keys):
        try:
            if await _start(key, now):
                started.append(key)
        except Exception as exc:  # noqa: BLE001 - a broken card must not block the rest of the pass
            log.warning("Room PM intake failed (%s)", type(exc).__name__)
    return started
