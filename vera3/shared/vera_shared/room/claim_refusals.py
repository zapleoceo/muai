"""Отказ в захвате карточки виден в её журнале, а не только в ответе инструмента."""
from __future__ import annotations

import logging
import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.lease_check import SEPARATOR
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
ACTION = "claim_refused"
#: клиент повторяет захват каждые несколько минут, журналу хватает одной записи на причину
REPEAT_AFTER = timedelta(hours=1)
REASON_CHARS = 500
#: срок чужой аренды сдвигается при каждом продлении, причина от этого не новая
_MOMENT = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+")


async def note_refusal(*, room: str, task_id: str, agent: str, session: str | None, instance: str | None,
                       reason: str) -> None:
    """В своей транзакции: захват уже откатился. Сбой записи не должен подменить сам отказ."""
    # в handle после разделителя стоит секрет экземпляра
    who, reason = instance.partition(SEPARATOR)[0] if instance else None, reason[:REASON_CHARS]
    try:
        async with get_session() as s:
            row = await s.get(RoomTaskRow, (room, task_id))
            if row is None or row.status in FINAL_STATUSES or await _said(s, room, task_id, agent, who, reason):
                return
            await record_event(s, room=room, task_id=task_id, kind="watchdog_action", agent=agent, session=session,
                               source_kind=SERVICE, text=f"Захват отклонён. {reason}",
                               data={"action": ACTION, "instance_id": who, "reason": reason})
    except SQLAlchemyError as exc:
        log.warning("refused claim of %s not recorded: %s", task_id, type(exc).__name__)


async def _said(s: AsyncSession, room: str, task_id: str, agent: str, who: str | None, reason: str) -> bool:
    event = RoomTaskEventRow
    told = await s.scalars(select(event.data).where(
        event.room == room, event.task_id == task_id, event.kind == "watchdog_action", event.agent == agent,
        event.data["action"].as_string() == ACTION, event.at > utc_naive_now() - REPEAT_AFTER))
    same = _MOMENT.sub("", reason)
    return any((data.get("instance_id"), _MOMENT.sub("", data.get("reason") or "")) == (who, same) for data in told)
