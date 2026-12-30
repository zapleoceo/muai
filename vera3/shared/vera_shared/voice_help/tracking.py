"""Взял ли кто-то срочную задачу — по журналу комнаты, и что делать, если нет.

«Взял» — только про ТЕКУЩЕГО держателя: `room_tasks.lease_holder` не `vera`, аренда
жива (`lease_until` > сейчас), и он получил задачу через `handoff_accept` или `offer_accepted` на текущем
`fencing_token` после последнего предложения (аттестованная задача не передаётся: там
хватает живого `claimed` держателя на текущем токене). Квитанция доставки (ack), старый
`claimed` агента с истёкшей арендой и сам диспетчер («Взял: vera» не бывает) — не в счёт.

Взявший пропал — `LOST`: держателя нет, а карточка снова ждёт исполнителя (в очереди или в работе с истёкшей
арендой, ничего не сдано, не ждёт срока, владельца или другого агента). Сданная работа без держателя — не пропажа.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for
from vera_shared.voice_help.policy import AGENT, ESCALATE_AFTER

TAKEN, ESCALATE, CLOSED, LOST = "taken", "escalate", "closed", "lost"
FINAL_TASK_STATUSES = FINAL_STATUSES


def _is_offer(data: object) -> bool:
    return isinstance(data, dict) and data.get("action") == "offer"


async def task_holder(room: str, task_id: str) -> tuple[str | None, str | None]:
    """→ (живой держатель, принявший передачу, или None; статус задачи или None, если нет)."""
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (room, task_id))
        return await holder_of(s, room, task_id, row)


async def holder_of(s: AsyncSession, room: str, task_id: str,
                    row: RoomTaskRow | None) -> tuple[str | None, str | None]:
    """То же в чужой сессии (строка задачи уже прочитана, возможно под блокировкой)."""
    ev = RoomTaskEventRow
    if row is None:
        return None, None
    holder = row.lease_holder
    if (not holder or holder == AGENT or row.lease_until is None
            or row.lease_until <= utc_naive_now()):
        return None, row.status
    attested = await attestation_for(s, room, task_id) is not None
    events = (await s.execute(
        select(ev.id, ev.kind, ev.agent, ev.fencing_token, ev.data).where(
            ev.room == room, ev.task_id == task_id,
            ev.kind.in_(("handoff_offer", "handoff_accept", "offer_accepted", "claimed"))).order_by(ev.id))).all()
    if attested:  # передача запрещена: dot берёт обычным claim на текущем токене
        claimed = any(e.kind == "claimed" and e.agent == holder
                      and e.fencing_token == row.fencing_token for e in events)
        return (holder if claimed else None), row.status
    last_offer = max((e.id for e in events
                      if e.kind == "handoff_offer" and _is_offer(e.data)), default=0)
    accepted = any(e.kind in ("handoff_accept", "offer_accepted") and e.agent == holder and e.id > last_offer
                   and e.fencing_token == row.fencing_token for e in events)
    return (holder if accepted else None), row.status


def next_step(state: str, elapsed: timedelta, holder: str | None,
              task_status: str | None, *, free: bool = True) -> str | None:
    """free: карточка снова ждёт исполнителя (`return_card.waits_for_executor`). Без этого нет ни пропажи,
    ни повышения срочности: работу сдали, поставили на ожидание, спросили владельца или предложили другому."""
    if holder:
        return TAKEN
    if task_status is None or task_status in FINAL_TASK_STATUSES:
        return CLOSED
    if not free:
        return None
    if state == "taken":
        return LOST
    if state == "opened" and elapsed >= ESCALATE_AFTER:
        return ESCALATE
    return None
