"""Что может прежний держатель, пока карточку ведёт или уже закрыл автовыпуск: сдать следующий PR и вернуть её в работу."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.auto_release import NAME
from vera_shared.office.pm_engine import PM
from vera_shared.room.lease_check import LeaseIdentity, resolve_instance
from vera_shared.room.personal import private_recipient
from vera_shared.room.rework import asks_rework, return_for_rework
from vera_shared.room.source_kind import SERVICE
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


def _positive_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


async def _pm_closed_release(s: AsyncSession, row: RoomTaskRow, closed: Event) -> bool:
    """Accept the journal of a PM closure immediately after a deployed release left work blocked."""
    fence = row.fencing_token
    if (closed.agent is not None or closed.source_kind is not None or closed.fencing_token != fence
            or (closed.data or {}).get("status") != DONE):
        return False
    preceding = (await s.scalars(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id,
        Event.id < closed.id).order_by(Event.id.desc()).limit(3))).all()
    if len(preceding) != 3:
        return False
    decision, block, deployed = preceding
    if (decision.kind != "metadata_updated" or decision.agent != PM
            or decision.source_kind != SERVICE or decision.fencing_token != fence):
        return False
    decision_data = decision.data or {}
    block_id = decision_data.get("block")
    if decision_data.get("action") != "pm_finished" or not _positive_id(block_id):
        return False
    if (block.id != block_id or block.kind != "released"
            or block.agent != NAME or block.source_kind not in (None, SERVICE)
            or block.fencing_token != fence or (block.data or {}).get("status") != "blocked"):
        return False
    if (deployed.kind != "metadata_updated" or deployed.agent != NAME
            or deployed.source_kind != SERVICE or deployed.fencing_token != fence):
        return False
    proof = deployed.data or {}
    merge = proof.get("merge")
    return (proof.get("action") == "auto_release" and proof.get("step") == "deployed"
            and isinstance(merge, str) and bool(merge) and _positive_id(proof.get("deploy")))


async def bring_back(s: AsyncSession, room: str, task_id: str, agent: str, fencing_token: int,
                     instance: str | None, reason: str) -> RoomTaskRow | None:
    """Закрытую сервером карточку DOT, Дуэт или последний держатель возвращают в очередь. None: это не тот случай.
    С пометкой «Возврат на доработку» готовую карточку возвращает любой агент: новую на то же самое не заводят."""
    identity = await resolve_instance(s, agent, instance)
    row = await _locked(s, room, task_id)
    if row is not None and row.status == DONE and asks_rework(reason):
        await return_for_rework(s, row, agent=agent, text=reason)
        await s.flush()
        await s.refresh(row)
        return row
    closed = await last_done_event(s, room, task_id) if row is not None and row.status == DONE else None
    if row is None or closed is None:
        return None
    seat = await s.get(RoomLeaseInstanceRow, identity.instance_id) if identity else None
    curator = private_recipient(agent, seat.label if seat else None) and fencing_token == row.fencing_token
    if not curator and not await _handed_over(s, row, agent, fencing_token, identity):
        return None
    if closed.agent != NAME and not await _pm_closed_release(s, row, closed):
        return None
    now = utc_naive_now()
    return_to_queue(row, by=By.BRING_BACK, now=now)
    row.note = reason
    await record_event(s, room=room, task_id=task_id, kind="released", agent=agent, at=now,
                       fencing_token=row.fencing_token, text=reason, data={"status": row.status})
    await s.flush()
    await s.refresh(row)
    return row
