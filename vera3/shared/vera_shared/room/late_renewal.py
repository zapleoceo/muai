"""Поздняя запись прежнего держателя: срок вышел, но карточку никто не взял.

Всё под блокировкой строки задачи. Опоздавший и новый исполнитель встают в очередь за одной строкой:
кто взял её первым, тот и держатель, второй видит уже изменённую строку.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.lease_instances import LeaseIdentity
from vera_shared.room.task_errors import LateRefused
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import IN_PROGRESS
from vera_shared.room.transitions import HOLDER, By, drop_lease, left_by, move, resume_lease
from vera_shared.room.work_start import BATCH

#: Поздняя запись продлевает аренду на столько же, на сколько её берёт обычный claim.
RENEWAL = timedelta(minutes=15)
MODE = "renewed"
_TAKEN = ("claimed", "handoff_accept", "rebind")
#: события, после которых прежняя аренда уже не «просто опоздала»
_TURNS = (*_TAKEN, "lease_expired", "released", "done", "cancelled", "recovered", "unblocked")


def same_instance(row: RoomTaskRow, identity: LeaseIdentity | None) -> bool:
    """Аренду вёл этот экземпляр в этой эпохе, либо обе стороны без экземпляра (legacy)."""
    if identity is None:
        return row.holder_instance is None
    return (row.holder_instance, row.holder_epoch) == (identity.instance_id, identity.epoch)


async def _expiry(s: AsyncSession, row: RoomTaskRow) -> Event | None:
    """Запись сторожа об истечении, если после неё с карточкой ничего не произошло."""
    last = await s.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind.in_(_TURNS),
    ).order_by(Event.id.desc()).limit(1))
    return last if last and last.kind == "lease_expired" and last.fencing_token == row.fencing_token else None


async def _left(s: AsyncSession, row: RoomTaskRow, expiry: Event,
                identity: LeaseIdentity | None) -> dict[str, Any] | None:
    """Кто держал истёкшую аренду. Прежние записи экземпляр не называют, его знает её последний захват.
    None: экземпляр неизвестен."""
    data = expiry.data or {}
    if "holder_instance" in data:
        return {**left_by(row), **data}
    taken = await s.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind.in_(_TAKEN),
        Event.fencing_token == row.fencing_token, Event.id < expiry.id).order_by(Event.id.desc()).limit(1))
    was = (taken.data or {}) if taken else {}
    if not (instance := was.get("to_instance") or was.get("instance_id")):
        return None
    # захват эпоху не пишет: ручка прежней эпохи сюда уже не проходит, поэтому годится нынешняя
    epoch = was.get("epoch") or row.holder_epoch or (identity.epoch if identity else None)
    return {"holder_session": taken.session, "holder_account": taken.account,
            "holder_instance": instance, "holder_epoch": epoch}


def in_queue(row: RoomTaskRow) -> bool:
    return row.status == "open" and not row.lease_holder


def is_late(row: RoomTaskRow, now: datetime) -> bool:
    return in_queue(row) or bool(row.lease_holder) and (row.lease_until is None or row.lease_until <= now)


async def regain(s: AsyncSession, row: RoomTaskRow, agent: str, identity: LeaseIdentity | None, *,
                 files: bool = True) -> str | None:
    """Сторож вернул карточку в очередь по сроку, но её никто не взял: держатель снова прежний.

    Срок не назначает, это делает вызывающий. Сданную, отобранную или уже выданную карточку не трогает.
    Файлы за это время мог занять другой: тогда держатель не меняется, а ответ называет причину.
    files=False: карточку сейчас же отпустят, файлы не сверяются."""
    from vera_shared.office import file_barrier

    if not in_queue(row):
        return None
    expiry = await _expiry(s, row)
    if expiry is None or (expiry.data or {}).get("holder") != agent:
        return None
    was = await _left(s, row, expiry, identity)
    if was is None:
        return "журнал не называет экземпляр прежней аренды. Возьмите карточку заново через claim"
    if (was["holder_instance"], was["holder_epoch"]) != (
            (identity.instance_id, identity.epoch) if identity else (None, None)):
        return None
    if files:
        await file_barrier.enter(s)  # the caller already holds it, taken before the row
        taker = file_barrier.Taker(agent, identity.instance_id if identity else None, was["holder_session"])
        if reason := await file_barrier.refusal(s, row, taker, via="claim"):
            return reason
    resume_lease(row, agent, was)
    return None


async def journal_renewal(s: AsyncSession, row: RoomTaskRow) -> None:
    """Сторож уже закрыл владение в журнале, поэтому продолжение той же аренды тоже записывается."""
    if await _expiry(s, row) is None:
        return
    from vera_shared.office.batch_claims import batch_id

    batch = await batch_id(s, row.room, row.task_id, row.fencing_token)
    await record_event(s, room=row.room, task_id=row.task_id, kind="rebind", agent=row.lease_holder,
                       session=row.holder_session, account=row.holder_account, fencing_token=row.fencing_token,
                       data={"mode": MODE, "from_instance": row.holder_instance, "to_instance": row.holder_instance,
                             "epoch": row.holder_epoch, **({BATCH: batch} if batch else {})})


async def _stopped(s: AsyncSession, row: RoomTaskRow, agent: str, now: datetime, files: bool) -> str | None:
    """Почему опоздавший не может продолжить. Живая аренда сюда не приходит."""
    from vera_shared.office import file_barrier
    from vera_shared.room.claim_gate import check_new_lease

    gate = await check_new_lease(s, row, now, agent=agent, via="claim")
    if row.status == "open":  # файлы уже проверил regain
        return gate.message if gate else None
    # свой вопрос владельцу держатель вправе снять или подтвердить и после срока, паузу владельца обойти не может
    if gate and gate.code in ("paused", "recovery_hold"):
        return gate.message
    if not files:
        return None
    return await file_barrier.refusal(
        s, row, file_barrier.Taker(agent, row.holder_instance, row.holder_session), via="claim")


async def renew_late(s: AsyncSession, row: RoomTaskRow, agent: str, now: datetime, *, files: bool = True) -> None:
    """Держатель, экземпляр и fencing_token уже сверены, барьер файлов взят раньше строки."""
    if reason := await _stopped(s, row, agent, now, files):
        if row.status == "open":
            drop_lease(row, HOLDER)  # a caller may catch the refusal and go on in the same transaction
        raise LateRefused(f"lease on {row.task_id!r} expired and the card may not be continued: {reason}")
    if row.status == "open":
        move(row, IN_PROGRESS, by=By.LATE)
    row.lease_until, row.updated_at, row.holder_seen_at = now + RENEWAL, now, now
    await journal_renewal(s, row)
