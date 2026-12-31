"""Трекер задач, шаг 2: прогресс, смена состояния и история. Всё — под живой арендой."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_claims import keep_waiting, not_its_turn
from vera_shared.office.pm_estimates import pm_rows, shown_estimate
from vera_shared.room import agent_pause, estimate
from vera_shared.room.owner_block import BY_HOLDER, PAUSE_KINDS, OwnerBlock, owner_block
from vera_shared.room.release_wait import release_ref
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.room.task_events import list_events, record_event
from vera_shared.room.task_lease import ended_wait, held_row
from vera_shared.room.task_status import BLOCKED, IN_PROGRESS
from vera_shared.room.tasks import clear_holder_wait, task_dict
from vera_shared.room.transitions import By, move
from vera_shared.room.wait_link import awaited_ci, has_mark
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

STATE_KINDS = ("paused", "review", "resumed", "blocked", "unblocked")
# paused/review живут только в журнале: статус задачи остаётся прежним
STATE_TO_STATUS = {"blocked": BLOCKED, "unblocked": IN_PROGRESS, "resumed": IN_PROGRESS}
MIN_CHECKPOINT_S, MAX_CHECKPOINT_S = 60, 86_400


async def _record_remaining(s: AsyncSession, row: RoomTaskRow, hours: float | str | None,
                            reason: str | None) -> dict[str, Any]:
    data = estimate.record(row, hours, reason)
    if not data or "estimate_reason" in data:
        return data
    previous = data["previous_estimate_hours"]
    if previous is None:
        pm = (await pm_rows(s, [row])).get((row.room, row.task_id), {})
        if initial := shown_estimate(pm):
            previous = initial["hours"]
    if previous is not None and data["estimate_hours"] > previous:
        raise ValueError(estimate.HINT_REASON)
    return data


async def progress(*, room: str, task_id: str, agent: str, fencing_token: int, result: str,
                   next_checkpoint_seconds: int | None = None,
                   instance: str | None = None,
                   remaining_hours: float | str | None = None,
                   estimate_reason: str | None = None) -> dict[str, Any]:
    if next_checkpoint_seconds is not None and not (
            MIN_CHECKPOINT_S <= next_checkpoint_seconds <= MAX_CHECKPOINT_S):
        raise ValueError(f"next_checkpoint_seconds must be {MIN_CHECKPOINT_S}.."
                         f"{MAX_CHECKPOINT_S}")
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance, text=result)
        return await progress_held(s, row, result=result, next_checkpoint_seconds=next_checkpoint_seconds,
                                   remaining_hours=remaining_hours, estimate_reason=estimate_reason)


async def progress_held(s: AsyncSession, row: RoomTaskRow, *, result: str,
                        next_checkpoint_seconds: int | None = None,
                        remaining_hours: float | str | None = None,
                        estimate_reason: str | None = None) -> dict[str, Any]:
    """Строку заблокировал и сверил `held_row` в этой же транзакции."""
    if await attestation_for(s, row.room, row.task_id):
        raise ValueError("attested task permits only receipt completion")
    now = utc_naive_now()
    if reason := await not_its_turn(s, row, now):
        raise TaskBusy(reason)
    estimated = await _record_remaining(s, row, remaining_hours, estimate_reason)
    row.last_progress_at, row.last_progress_text, row.updated_at = now, result, now
    ended = ended_wait(clear_holder_wait(row), now)  # результат закрывает ожидание держателя, не владельца
    if next_checkpoint_seconds is not None:
        row.next_checkpoint_at = now + timedelta(seconds=next_checkpoint_seconds)
    await record_event(s, room=row.room, task_id=row.task_id, kind="progress", agent=row.lease_holder, at=now,
                       session=row.holder_session, account=row.holder_account,
                       fencing_token=row.fencing_token, text=result,
                       data={"next_checkpoint_seconds": next_checkpoint_seconds, **estimated})
    await keep_waiting(s, row, now)
    await s.refresh(row)
    return {**task_dict(row), **ended, **estimate.hint_field(
        estimate.progress_hint(row, remaining_hours, estimated))}


async def estimate_held(s: AsyncSession, row: RoomTaskRow, *, remaining_hours: float | str,
                        estimate_reason: str | None = None) -> dict[str, Any]:
    """Подтверждение или уточнение оценки под той же арендой, без завершения ожидания."""
    if await attestation_for(s, row.room, row.task_id):
        raise ValueError("attested task permits only receipt completion")
    hours = estimate.hours(remaining_hours)
    data = await _record_remaining(s, row, hours, estimate_reason)
    if not data:
        raise ValueError(estimate.HINT_BAD)
    row.updated_at = utc_naive_now()
    await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=row.lease_holder,
                       session=row.holder_session, account=row.holder_account, at=row.updated_at,
                       fencing_token=row.fencing_token, data={"metadata_changed": True, **data})
    return task_dict(row)


def check_state(state: str) -> None:
    if state not in STATE_KINDS:
        raise ValueError(f"state must be one of {', '.join(STATE_KINDS)}")


async def set_state(*, room: str, task_id: str, agent: str, fencing_token: int, state: str,
                    reason: str, instance: str | None = None) -> dict[str, Any]:
    check_state(state)
    try:
        async with get_session() as s:
            row = await held_row(s, room, task_id, agent, fencing_token, instance, text=reason)
            return await set_state_held(s, row, state=state, reason=reason)
    except StaleLease:
        # Аренды нет: паузу исполнителя снимает её автор или постоянная учётка Студии.
        lifted = await agent_pause.lift(room=room, task_id=task_id, agent=agent,
                                        reason=reason) if state == "resumed" else None
        if lifted is None:
            raise
        return lifted


async def set_state_held(s: AsyncSession, row: RoomTaskRow, *, state: str, reason: str) -> dict[str, Any]:
    check_state(state)
    if await attestation_for(s, row.room, row.task_id):
        raise ValueError("attested task permits only receipt completion")
    if state in ("resumed", "unblocked") and (await owner_block(s, row)).active:
        raise OwnerBlock(f"set_state({state}): task {row.task_id!r} awaits the owner; "
                         "only the owner's resolution lifts the block")
    now = utc_naive_now()
    if (state in ("resumed", "unblocked") and row.waiting_until is not None and row.waiting_until <= now
            and not row.waiting_decision_owner and not has_mark(row.waiting_reason or "")
            and not release_ref(row) and not await awaited_ci(s, row)):
        clear_holder_wait(row)
    if state in STATE_TO_STATUS:
        move(row, STATE_TO_STATUS[state], by=By.HOLDER)
    row.updated_at = now
    await record_event(s, room=row.room, task_id=row.task_id, kind=state, agent=row.lease_holder, at=row.updated_at,
                       session=row.holder_session, account=row.holder_account,
                       fencing_token=row.fencing_token, text=reason,
                       data={"by": BY_HOLDER} if state in PAUSE_KINDS else None)
    await s.refresh(row)
    return task_dict(row)


async def history(*, room: str, task_id: str, since_id: int | None,
                  limit: int) -> list[dict[str, Any]]:
    async with get_session() as s:
        return await list_events(s, room=room, task_id=task_id, since_id=since_id,
                                 limit=limit)
