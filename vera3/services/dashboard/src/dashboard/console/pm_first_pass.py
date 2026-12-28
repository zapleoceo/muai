"""Admit new Room development orders into the same PM queue as Studio and inbox."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine, pm_intake, pm_owner_choice
from vera_shared.office.intake_common import auto_pickup, office_room
from vera_shared.office.pm_admission import (
    architecture_order,
    new_order,
    requires_brief,
)
from vera_shared.office.pm_admission import available as available
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, PREPARATION, has_pm_ref
from vera_shared.room.task_events import record_event
from vera_shared.room.task_refs import MAX_REFS
from vera_shared.timeutil import utc_naive_now

from dashboard import pm_sweep
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)


async def pending_admission(card: Task) -> bool:
    """A skipped row still belongs to admission. A reminder must not change its eligibility."""
    try:
        return bool(card.auto_pickup and card.status == "open" and pm_engine.takes_new() and auto_pickup()
                    and card.responsible in pm_owner_choice.PENDING_ASSIGNEES
                    and not card.waiting_reason and len(card.refs or ()) < MAX_REFS
                    and not has_pm_ref(card.task_id, card.refs or ()) and new_order(card)
                    and await requires_brief(card))
    except Exception as exc:
        log.warning("Room PM admission check deferred (%s)", type(exc).__name__)
        return True


def _draft(card: Task, proof: int, at: str, attempts: int) -> dict:
    return {"project": card.project, "title": card.title, "goal": card.next_action or card.title,
            **({"needs_architecture": True} if architecture_order(card) else {}),
            "event_id": None, "room_event_id": proof, "trusted": False, "by_owner": False,
            "department_owner": pm_engine.PM, "priority": card.priority, "at": at,
            "attempts": attempts, "sources": [], "state": "queued", "stage": PREPARATION,
            "estimate_pending": True, "responsible": card.responsible, "reason": MISSING_ESTIMATE}


async def current(db: AsyncSession, card: Task | None, live: dict, *, refresh_locked: bool = False) -> bool:
    if (not card or live.get("manual") or not await pm_owner_choice.room_provenance(db, card, live)
            or not await available(db, card, utc_naive_now(), pending=True)):
        return False
    if (card.title == live["title"] and (card.next_action or card.title) == live["goal"]
            and bool(live.get("needs_architecture")) == architecture_order(card)):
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
        if not card or not new_order(card) or not await requires_brief(card):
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
