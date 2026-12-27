"""An executor that is gone stops being responsible for its open cards. The lease, the wait and the history stay."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.delivery import coordinator, selection
from vera_shared.office import pm_owner_choice
from vera_shared.office.absence import presence_of
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.intake_common import office_room
from vera_shared.office.name_book import shown_name
from vera_shared.office.pm_recovery import is_external
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.owner_block import BY_OWNER, pause_state
from vera_shared.room.personal import is_personal
from vera_shared.room.release_wait import release_ref
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.wait_link import WAIT_PIN_CLEARED, awaited_ci, wait_events
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
ACTION = "responsible_replaced"
_FINAL = FINAL_STATUSES


def _own_timer(row: Task) -> bool:
    """The end of this wait returns the card to the queue only while its own session is named, see pm_recovery."""
    return bool(row.waiting_until and not row.auto_pickup and not row.lease_holder
                and row.status == "in_progress" and row.holder_session == row.responsible)


async def _successor(db: AsyncSession, row: Task, now: datetime) -> str:
    """The holder of a live lease, else the common pool, else a coordinator: nobody picks up a manual card."""
    if row.lease_holder and row.lease_until and row.lease_until > now:
        return row.holder_session or row.lease_holder
    if row.auto_pickup:
        policy = await pm_owner_choice.policy_for(db, row)
        if _pm_controls_selection(row, policy):
            if (row.recovery_hold or release_ref(row) or await under_review(db, row) or await awaited_ci(db, row)
                    or await attestation_for(db, row.room, row.task_id) or await _delivery_pending(db, row, now)
                    or await unresolved(db, row.room, row.task_id)):
                return row.responsible or ""
            item = await db.get(Item, ("office_pm", row.task_id), with_for_update=True, populate_existing=True)
            if not item or not _pm_controls_selection(row, item.body):
                return row.responsible or ""
            _clear_pm_selection(item)
            return pm_owner_choice.PM_WAITING_ASSIGNEE
        return SERVER_DISPATCHER
    return (await coordinator.choose(db, now, selection.PM)).owner


def _pm_controls_selection(row: Task, policy: dict | None) -> bool:
    return bool(policy and policy.get("state") == "ready" and "access_required" in policy
                and policy.get("responsible") == row.responsible and not policy.get("manual")
                and policy.get("stage") in (pm_owner_choice.CHOOSING, pm_owner_choice.ISSUED)
                and not is_self_pickup(row.project))


def _clear_pm_selection(item: Item) -> None:
    item.body = {**item.body, "responsible": pm_owner_choice.PM_WAITING_ASSIGNEE,
                 "executor_instance": None, "executor_epoch": None,
                 "executor_principal": None, "executor_model": None}


async def _delivery_pending(db: AsyncSession, row: Task, now: datetime) -> bool:
    body, stamp = Item.body, now.isoformat(timespec="microseconds")
    state, deadline = body["state"].as_string(), body["deadline"].as_string()
    ticket = exists().where(
        Item.kind == "inbox_delivery", body["room"].as_string() == row.room,
        body["task"].as_string() == row.task_id,
        or_(state == "queued", and_(state == "sent", or_(deadline.is_(None), deadline > stamp)),
            and_(body["fence"].as_string().is_not(None), body["due"].as_string() > stamp)),
    )
    offer = exists().where(
        Offer.room == row.room, Offer.task_id == row.task_id, Offer.state == "sent", Offer.expires_at > now,
    )
    return bool(await db.scalar(select(or_(ticket, offer))))


async def _clear_wait_pin(db: AsyncSession, row: Task, now: datetime) -> bool:
    if (not row.auto_pickup or row.created_by != "office_dashboard"
            or (row.lease_holder and (not row.lease_until or row.lease_until > now))
            or row.recovery_hold or release_ref(row)):
        return False
    item = await db.get(Item, ("office_pm", row.task_id))
    pin = (item.body or {}) if item else {}
    # Only the PM's recorded selection proves a technical pin; a label alone does not.
    if (pin.get("state") != "ready" or pin.get("project") != row.project or pin.get("manual")
            or pin.get("responsible") != row.responsible or not pin.get("executor_principal")):
        return False
    if (await under_review(db, row) or await awaited_ci(db, row)
            or await attestation_for(db, row.room, row.task_id) or await unresolved(db, row.room, row.task_id)
            or await _delivery_pending(db, row, now)):
        return False
    previous, fence = row.responsible, row.fencing_token
    carried = {}
    wait = (await wait_events(db, [row])).get(row.task_id) if row.waiting_until else None
    if wait and wait.fencing_token == fence:
        carried["waiting"] = wait.id
    if row.status == "blocked":
        block = await db.scalar(select(Event.id).where(
            Event.room == row.room, Event.task_id == row.task_id, Event.fencing_token == fence,
            Event.kind == "blocked",
        ).order_by(Event.id.desc()).limit(1))
        if block is not None:
            carried["blocked"] = block
    if item and _pm_controls_selection(row, pin):
        _clear_pm_selection(item)
        row.responsible = pm_owner_choice.PM_WAITING_ASSIGNEE
    else:
        row.responsible = None
    row.fencing_token += 1
    await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action", agent="watchdog",
                       source_kind=SERVICE, at=now, fencing_token=row.fencing_token,
                       text=f"Снят устаревший выбор исполнителя {await shown_name(db, previous)}. Ожидание сохранено.",
                       data={"action": WAIT_PIN_CLEARED, "previous": previous, "previous_fence": fence,
                             **({"carried": carried} if carried else {})})
    return True


async def _replace(room: str, key: str, now: datetime) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
        if (not row or row.status in _FINAL or not row.responsible or row.pending_handoff_to or is_personal(row) or is_external(row)
                or _own_timer(row) or (await presence_of(db, [row.responsible], now)).get(row.responsible, True)
                or await pm_owner_choice.owner_assigned(db, row)):
            return False
        if row.status == "blocked" or row.waiting_until or row.waiting_decision_owner:
            if (await pause_state(db, room, key))[BY_OWNER]:
                return False
            return await _clear_wait_pin(db, row, now)
        previous, chosen = row.responsible, await _successor(db, row, now)
        if not chosen or chosen == previous:
            return False
        row.responsible = chosen
        await record_event(db, room=room, task_id=key, kind="watchdog_action", agent="watchdog",
                           source_kind=SERVICE, fencing_token=row.fencing_token,
                           text=f"{await shown_name(db, previous)} в архиве или не на связи больше суток. "
                                f"Ответственный теперь {await shown_name(db, chosen)}.",
                           data={"action": ACTION, "previous": previous, "responsible": chosen})
        return True


async def replace_absent(now: datetime | None = None) -> list[str]:
    """One pass over the open cards. A card without a present coordinator to name waits for the next pass."""
    now = now or utc_naive_now()
    room = office_room()
    async with get_session() as db:
        named = (await db.execute(select(Task.task_id, Task.responsible).where(
            Task.room == room, Task.status.not_in(_FINAL), Task.responsible.is_not(None),
            Task.personal.is_not(True)).order_by(Task.task_id))).all()
        here = await presence_of(db, {name for _, name in named}, now) if named else {}
    replaced = []
    for key, name in named:
        try:
            if not here.get(name, True) and await _replace(room, key, now):
                replaced.append(key)
        except Exception as exc:
            log.warning("Absent responsible kept: %s", type(exc).__name__)
    return replaced
