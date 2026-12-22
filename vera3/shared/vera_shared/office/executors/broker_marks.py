"""След прогона брокера в журнале карточки (поле broker_run события progress): только чтение.
Нужен и исполнителю, и диспетчеру, поэтому здесь нет других модулей исполнителя.

`refused` (брокер точно ничего не создал) закрывает постановку сам, `settled` — вместе с
освобождением карточки. `submitting` и `started` не закрывает ничто: прогон мог начаться."""
from __future__ import annotations

from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

BROKER_PREFIX = "broker-"
_STATE = ("broker_run", "state")


def mark_state(event: Any) -> Any:
    return event.data[_STATE].as_string()


async def open_mark(s: AsyncSession, room: str, task_id: str) -> RoomTaskEventRow | None:
    """Последняя постановка, не доведённая до карточки; None — новый прогон безопасен."""
    ev = RoomTaskEventRow
    row = await s.scalar(select(ev).where(
        ev.room == room, ev.task_id == task_id, ev.kind == "progress",
        mark_state(ev).is_not(None)).order_by(ev.id.desc()).limit(1))
    if row is None or row.data is None:
        return None
    state = row.data["broker_run"]["state"]
    if state == "refused":
        return None
    if state == "settled" and await s.scalar(select(exists().where(
            ev.room == room, ev.task_id == task_id, ev.kind == "released",
            ev.fencing_token == row.fencing_token, ev.id > row.id))):
        return None
    return row


async def unresolved(s: AsyncSession, room: str, task_id: str) -> bool:
    return await open_mark(s, room, task_id) is not None


def has_live_mark() -> Any:
    """SQL-условие для выборки карточек: последний след — `submitting` или `started`."""
    ev, later = RoomTaskEventRow, aliased(RoomTaskEventRow)
    newer = exists().where(
        later.room == ev.room, later.task_id == ev.task_id, later.id > ev.id,
        later.kind == "progress", mark_state(later).is_not(None)).correlate(ev)
    return exists().where(
        ev.room == RoomTaskRow.room, ev.task_id == RoomTaskRow.task_id, ev.kind == "progress",
        mark_state(ev).in_(("submitting", "started")), ~newer)
