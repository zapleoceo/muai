"""Какие события карточки решают подбор. Их смысл по порядку разбирает broker_returns.py."""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.auto_release import HAND_IN, HAND_IN_ENDS, NAME, RETURN_AUTHOR
from vera_shared.office.auto_release.words import NEXT_STEP
from vera_shared.office.dispatch.retry_repo import CI_RED, HUMAN_REOPEN, REVIEW_REMARK
from vera_shared.office.executors.broker_marks import CHECKED, mark_state
from vera_shared.office.executors.broker_return_record import RETURNED
from vera_shared.room.ci_hand_in import CI_MERGED
from vera_shared.room.source_kind import HUMAN, SERVICE

#: действие записи, которой PM возвращает карточку в очередь
PM_RETURN = "pm_requeue"
#: записи прежней проверки кода: карточку они не держат
ADVISED = ("qa_submitted", "qa_passed", "qa_deployed")
#: снятие блокировки, которое несёт замечания к сданному PR
WITH_REMARKS = (CI_RED, REVIEW_REMARK)


def _reopened_by_person() -> Any:
    ev = RoomTaskEventRow
    return or_(and_(ev.source_kind == HUMAN, ev.kind.in_(HUMAN_REOPEN)),
               and_(ev.kind == "progress", mark_state(ev) == CHECKED))


async def return_events(s: AsyncSession, room: str, task_id: str) -> Result[Any]:
    """События карточки, которые решают подбор, по порядку."""
    ev = RoomTaskEventRow
    return await s.execute(select(
        ev.id, ev.at, ev.kind, ev.agent, ev.fencing_token, ev.text, ev.data,
        _reopened_by_person().label("reset"),
    ).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_((*HAND_IN_ENDS, "rebind", "qa_rejected", "review", "answered", *ADVISED)),
            _reopened_by_person(),
            and_(ev.kind == "watchdog_action", ev.data["action"].as_string().in_((RETURNED, PM_RETURN))),
            and_(ev.kind == "waiting", ev.data["action"].as_string() == CI_MERGED),
            and_(ev.kind == "progress", mark_state(ev) == "settled"),
            and_(ev.kind == "metadata_updated", ev.agent == NAME, ev.source_kind == SERVICE,
                 ev.data["action"].as_string().in_((NEXT_STEP, RETURN_AUTHOR))),
            and_(ev.kind == "metadata_updated", ev.data["action"].as_string() == HAND_IN,
                 ev.data["sha"].as_string().is_not(None))),
    ).order_by(ev.id))
