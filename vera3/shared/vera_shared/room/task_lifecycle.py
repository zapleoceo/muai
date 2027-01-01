"""Освобождение аренды задачи: закрытие, возврат в очередь, пауза по лимиту исполнителя
(`release`, `release_held`). Захват — `task_take`, правка под арендой — `task_update`."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import outgoing_editor
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_claims import keep_waiting, not_its_turn
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.room import after_release, ci_hand_in
from vera_shared.room.ci_hand_in import HandIn
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.office_report import owner_result_text
from vera_shared.room.owner_block import OwnerBlock, owner_awaited
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait, held_row
from vera_shared.room.task_status import OPEN, RELEASE_STATUSES
from vera_shared.room.task_view import task_dict
from vera_shared.room.transitions import (
    HANDOFF,
    LEASE,
    By,
    drop_lease,
    move,
    return_to_queue,
)
from vera_shared.room.wait_link import awaited_ci, has_mark
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


async def release(*, room: str, task_id: str, agent: str, fencing_token: int,
                  status: str, note: str | None = None, owner_result: str | None = None,
                  instance: str | None = None, keep_wait: bool = True,
                  executor_quota_seconds: int | None = None, pause_self: bool = False,
                  review: str | None = None,
                  ci: tuple[CiCheck, HandIn] | None = None) -> dict[str, Any]:
    """keep_wait=False: ожидание было частью работы самого отпускающего и кончилось вместе с ней.
    review: что сдано на проверку. Карточка ждёт проверяющего, а не помощи.
    ci: полный CI сданного, его ожидание начинается вместе с освобождением.
    Закрытую сервером карточку status=open с причиной в note возвращает в очередь без аренды."""
    async with get_session() as s:
        try:
            row = await held_row(s, room, task_id, agent, fencing_token, instance, files=False,
                                 text="\n".join(filter(None, (note, owner_result))))
        except StaleLease:
            if status == OPEN and note and (
                    back := await after_release.bring_back(s, room, task_id, agent, fencing_token, instance, note)):
                return task_dict(back)
            raise
        return await release_held(s, row, status=status, note=note, owner_result=owner_result, keep_wait=keep_wait,
                                  executor_quota_seconds=executor_quota_seconds, pause_self=pause_self,
                                  review=review, ci=ci)


async def release_held(s: AsyncSession, row: RoomTaskRow, *, status: str, note: str | None = None,
                       owner_result: str | None = None, keep_wait: bool = True,
                       executor_quota_seconds: int | None = None, pause_self: bool = False,
                       review: str | None = None,
                       ci: tuple[CiCheck, HandIn] | None = None) -> dict[str, Any]:
    """Строку заблокировал и сверил `held_row` в этой же транзакции."""
    room, task_id, agent, fencing_token = row.room, row.task_id, row.lease_holder, row.fencing_token
    delivery: dict[str, Any] = {"status": status}
    if executor_quota_seconds is not None:
        if status != "open" or not 60 <= executor_quota_seconds <= 7 * 86400:
            raise ValueError("executor quota return requires open and a bounded reset")
        delivery["executor_quota"] = True
    if owner_result is not None:
        if status != "done":
            raise ValueError("owner_result requires done")
        # Reject unsafe links before formatting. Delivery later compares against this exact event.
        prepared = outgoing_editor.prepare(owner_result_text(owner_result), channel="telegram_bot",
                                           audience="owner", purpose="report", markup="markdown")
        delivery["owner_result"] = owner_result_text(prepared)
    if status not in RELEASE_STATUSES:
        raise ValueError(f"release status must be one of {', '.join(RELEASE_STATUSES)}")
    if await attestation_for(s, room, task_id) and (status != "open" or executor_quota_seconds is not None):
        raise TaskBusy("attested task needs receipt completion or open release")
    state = await owner_awaited(s, row)
    if state.active and status != "blocked":
        raise OwnerBlock(f"release({status}): task {task_id!r} awaits the owner "
                         f"({', '.join(state.reasons())}); release only to blocked")
    if status == "done" and (reason := await not_its_turn(s, row, utc_naive_now())):
        raise TaskBusy(reason)
    now = utc_naive_now()
    capacity_wait = (row.auto_pickup and quota_only(row.waiting_reason) and not row.waiting_decision_owner
                     and not await awaited_ci(s, row) and not await unresolved(s, room, task_id))
    if executor_quota_seconds is not None:
        if not row.auto_pickup:
            raise TaskBusy("manual-pickup card retains its holder wait")
        if row.pending_handoff_to or await unresolved(s, room, task_id):
            raise TaskBusy("confirm the previous run or handoff before returning the card for quota")
        from vera_shared.office.dispatch.waits_repo import record_quota_pause
        from vera_shared.office.registry.registry_repo import executor_for_update

        # A caller may pause only its own witnessed instance and epoch.
        if pause_self and row.holder_instance:
            registered = await executor_for_update(s, row.holder_instance)
            if (registered and registered.principal == agent
                    and registered.epoch == row.holder_epoch):
                until = now + timedelta(seconds=executor_quota_seconds)
                registered.paused_until = max(registered.paused_until or now, until)
                record_quota_pause(s, registered.executor_id, now, until)
    drop_lease(row, (*LEASE, *HANDOFF))
    if status != OPEN:
        move(row, status, by=By.RELEASE)
    manual_block = (status == "blocked" and keep_wait and row.waiting_until and row.waiting_reason
                    and not row.auto_pickup
                    and not row.waiting_decision_owner and not state.active and review is None
                    and not row.depends_on and not has_mark(row.waiting_reason)
                    and not await awaited_ci(s, row))
    if manual_block:
        delivery["manual_wait"] = True
    elif (status != "open" or not keep_wait or not row.waiting_until or row.waiting_until <= now
          or capacity_wait):
        clear_holder_wait(row)
        if capacity_wait:
            await record_event(s, room=room, task_id=task_id, kind="wait_resolved", agent=agent, at=now,
                               session=row.holder_session, account=row.holder_account,
                               fencing_token=fencing_token, data={"executor_quota": True})
    if note is not None:
        row.note = note
    row.updated_at = now
    await record_event(
        s, room=room, task_id=task_id, kind="done" if status == "done" else "released",
        agent=agent, at=now, session=row.holder_session, account=row.holder_account,
        fencing_token=fencing_token, text=note, data=delivery,
    )
    if review is not None:
        await record_event(s, room=room, task_id=task_id, kind="review", agent=agent, at=now,
                           fencing_token=fencing_token, text=f"Сдано на проверку: {review}")
        if ci is not None:
            await ci_hand_in.start(s, row, agent, *ci)
    await keep_waiting(s, row, row.updated_at)
    if status == OPEN:  # last: the journal and the rest of the batch still need the holder
        return_to_queue(row, by=By.RELEASE, now=now)
        await s.flush()
    await s.refresh(row)
    return task_dict(row)
