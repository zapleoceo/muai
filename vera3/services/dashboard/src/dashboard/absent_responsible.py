"""An executor that is gone stops being responsible for its open cards. The lease, the wait and the history stay."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_owner_choice
from vera_shared.office.absence import presence_of
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.name_book import shown_name
from vera_shared.room.personal import is_personal
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import coordinator, selection
from dashboard.pm_recovery import is_external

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
        return SERVER_DISPATCHER
    return (await coordinator.choose(db, now, selection.PM)).owner


async def _replace(room: str, key: str, now: datetime) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
        if (not row or row.status in _FINAL or not row.responsible or row.pending_handoff_to or is_personal(row) or is_external(row)
                or _own_timer(row) or (await presence_of(db, [row.responsible], now)).get(row.responsible, True)
                or await pm_owner_choice.owner_assigned(db, row)):
            return False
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
