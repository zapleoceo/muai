"""Closing without code: another agent confirms the work needed no code change and no PR."""
from __future__ import annotations

from sqlalchemy import or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.office.auto_release import HAND_IN
from vera_shared.redact_view import redact_view
from vera_shared.room.qa import WORKER, _guard, _write, latest
from vera_shared.room.qa_independence import require_independent, reviewer_of
from vera_shared.room.qa_release import _confirmed
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

NO_CODE = "no_code_confirmed"


async def confirm_no_code(*, room, task_id, reviewer, reason, instance=None):
    """An independent reviewer confirms the work was done without code changes and without a PR."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Нужно обоснование: что проверено и почему изменения кода не требовались")
    if reviewer == WORKER:
        raise TaskBusy("Подтвердить задачу без кода может только агент, который проверил результат")
    async with get_session() as db:
        row = await _locked(db, room, task_id)
        if not row:
            raise TaskBusy("Карточка не найдена")
        if (row.status not in HELD_STATUSES or not row.lease_holder
                or not row.lease_until or row.lease_until <= utc_naive_now()):
            raise TaskBusy("Нет действующей аренды разработчика по карточке")
        who = await reviewer_of(db, reviewer, instance)
        await require_independent(db, row, who, no_code=True)
        previous = await latest(db, row)
        if not previous:
            raise TaskBusy("ОТК по карточке не назначен")
        if (previous.data or {}).get("qa_required") is False:
            return {"status": "qa_not_required"}
        submitted = await db.scalar(select(Event.id).where(
            Event.room == row.room, Event.task_id == row.task_id,
            or_(Event.kind == "qa_submitted",
                (Event.kind == "metadata_updated") & (Event.data["action"].as_string() == HAND_IN))).limit(1))
        if previous.kind != "qa_required" or submitted:
            raise TaskBusy("По карточке уже сдан PR. Дождитесь его выпуска, "
                           "подтверждение без кода недоступно.")
        await _guard(db, row)
        if _confirmed(previous, row):
            return {"status": NO_CODE, "revision": previous.id}
        note = redact_view(reason)[:1500]
        data = {"no_code": True, "reason": note, "reviewer": reviewer, "reviewer_instance": who[1],
                "developer": row.lease_holder, "developer_instance": row.holder_instance, "project": row.project}
        text = f"ОТК: задача выполнена без изменения кода, PR не требуется. Подтвердил {reviewer}. {note}"
        event = await _write(db, row, "qa_required", data, text, reviewer, row.lease_holder)
        return {"status": NO_CODE, "revision": event.id}
