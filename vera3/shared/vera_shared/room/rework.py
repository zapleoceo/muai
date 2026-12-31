"""Возврат на доработку: законченная карточка снова идёт в очередь, новая на то же самое не заводится."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_block import clear_all_wait
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

MARK = "Возврат на доработку"


def asks_rework(note: str | None) -> bool:
    return (note or "").lstrip().casefold().startswith(MARK.casefold())


async def return_for_rework(s: AsyncSession, row: RoomTaskRow, *, agent: str, text: str, human: bool = False) -> None:
    """Строка заблокирована вызывающим. ТЗ (`brief`) остаётся прежним, замечание становится следующим шагом."""
    if row.status not in FINAL_STATUSES:
        raise TaskBusy(f"task {row.task_id!r} is {row.status}: it is already in work")
    if await attestation_for(s, row.room, row.task_id):
        raise TaskBusy("attested task is returned through dot")
    now = utc_naive_now()
    step = text if asks_rework(text) else f"{MARK}: {text}"
    clear_all_wait(row)
    prior = return_to_queue(row, by=By.REWORK, now=now)
    row.auto_pickup = True
    row.next_action = row.note = step
    # Прежний отчёт называет выпущенный PR: по нему карточку снова сочли бы готовой.
    row.last_progress_at = row.last_progress_text = None
    # Возврат владельцем пишется как его «Вернуть в очередь»: счётчики попыток и сверка выпуска уже знают эту запись.
    await record_event(s, room=row.room, task_id=row.task_id, kind="unblocked" if human else "released", agent=agent,
                       at=now, fencing_token=row.fencing_token, text=step, source_kind=HUMAN if human else None,
                       data={"by": "owner" if human else agent, "status": row.status, "rework": True, "prior_status": prior,
                             "auto_pickup": True, "reason": step})
