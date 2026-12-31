"""Снятие паузы исполнителя без аренды.

Паузу поставил агент под своей арендой, а аренды у карточки уже нет: очередь и оферы её
не выдают, `set_state(resumed)` требует аренду. Снять такую паузу, не дожидаясь срока PM и
не привлекая владельца, могут поставивший её агент и постоянные учётки Студии. Пауза и
ожидание владельца, его вопросы и чужая живая аренда остаются как были.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room.owner_block import (
    BY_HOLDER,
    HOLDER_PAUSE,
    pause_slots,
    require_no_owner_block,
)
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.room.task_view import task_dict
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

#: постоянные учётки Студии: снимают паузу любого исполнителя
ROOT_AGENTS = frozenset({"dot", "claude-duet"})
#: `data.lift` события `resumed`, записанного без аренды
NO_LEASE = "no_lease"


async def lift(*, room: str, task_id: str, agent: str, reason: str) -> dict[str, Any] | None:
    """Карточка после снятия паузы или None, если случай не этот и действует прежний отказ аренды.

    Пишется одно событие `resumed` держателя с автором и причиной. Статус, автоподбор и аренда
    не меняются: карточку дальше берут обычным порядком. Блок владельца даёт `OwnerBlock`."""
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None or row.status in FINAL_STATUSES:
            return None
        now = utc_naive_now()
        if row.lease_holder and row.lease_until and row.lease_until > now:
            return None
        event = RoomTaskEventRow
        last = (await s.execute(select(event.kind, event.agent).where(
            event.room == room, event.task_id == task_id, pause_slots()[HOLDER_PAUSE],
        ).order_by(event.id.desc()).limit(1))).first()
        if last is None or last.kind != "paused":
            return None
        if agent not in ROOT_AGENTS and agent != last.agent:
            return None
        if await attestation_for(s, room, task_id):
            return None
        await require_no_owner_block(s, row, "set_state(resumed)")
        row.updated_at = now
        await record_event(s, room=room, task_id=task_id, kind="resumed", agent=agent, at=now,
                           fencing_token=row.fencing_token, text=reason,
                           data={"by": BY_HOLDER, "actor": agent, "lift": NO_LEASE,
                                 "paused_by": last.agent})
        await s.flush()
        await s.refresh(row)
        return task_dict(row)
