"""Что может прежний держатель, пока карточку ведёт или уже закрыл автовыпуск: сдать следующий PR и вернуть её в работу."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.auto_release import NAME
from vera_shared.room.lease_check import LeaseIdentity, resolve_instance
from vera_shared.room.personal import private_recipient
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import DONE
from vera_shared.room.task_store import _locked, last_done_event
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.timeutil import utc_naive_now


async def taken_by_server(s: AsyncSession, row: RoomTaskRow) -> Event | None:
    """Взятие карточки сервером: в нём записано, у кого он её принял."""
    return await s.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "claimed", Event.agent == NAME,
        Event.fencing_token == row.fencing_token).order_by(Event.id.desc()).limit(1))


async def _handed_over(s: AsyncSession, row: RoomTaskRow, agent: str, fencing_token: int,
                       identity: LeaseIdentity | None) -> bool:
    """Сервер принял карточку у этого экземпляра. Взятие сервером подняло номер захвата на единицу."""
    taken = await taken_by_server(s, row)
    return (taken is not None and fencing_token == row.fencing_token - 1 and taken.data.get("from") == agent
            and taken.data.get("from_instance") == (identity.instance_id if identity else None))


async def released_row(s: AsyncSession, room: str, task_id: str, agent: str, fencing_token: int,
                       instance: str | None) -> RoomTaskRow | None:
    """Карточка под блокировкой, если сервер ещё выпускает её после сдачи этого держателя."""
    identity = await resolve_instance(s, agent, instance)
    row = await _locked(s, room, task_id)
    if row is None or row.lease_holder != NAME or not await _handed_over(s, row, agent, fencing_token, identity):
        return None
    return row


async def bring_back(s: AsyncSession, room: str, task_id: str, agent: str, fencing_token: int,
                     instance: str | None, reason: str) -> RoomTaskRow | None:
    """Закрытую сервером карточку DOT, Дуэт или последний держатель возвращают в очередь. None: это не тот случай."""
    identity = await resolve_instance(s, agent, instance)
    row = await _locked(s, room, task_id)
    closed = await last_done_event(s, room, task_id) if row is not None and row.status == DONE else None
    if row is None or closed is None or closed.agent != NAME:
        return None
    seat = await s.get(RoomLeaseInstanceRow, identity.instance_id) if identity else None
    curator = private_recipient(agent, seat.label if seat else None) and fencing_token == row.fencing_token
    if not curator and not await _handed_over(s, row, agent, fencing_token, identity):
        return None
    now = utc_naive_now()
    return_to_queue(row, by=By.BRING_BACK, now=now)
    row.note = reason
    await record_event(s, room=room, task_id=task_id, kind="released", agent=agent, at=now,
                       fencing_token=row.fencing_token, text=reason, data={"status": row.status})
    await s.flush()
    await s.refresh(row)
    return row
