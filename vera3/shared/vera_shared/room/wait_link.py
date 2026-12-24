"""Which card a waiting card waits for, and whether that card has finished since.

The link has to be proven: the card is in `depends_on` and the wait itself names it."""
from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.privacy import visible

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def named_cards(row: RoomTaskRow) -> set[str]:
    """Words of the wait that may be card numbers, without the card itself."""
    words = {word.rstrip("._-") for word in _WORD.findall(row.waiting_reason or "")}
    return (words | {row.waiting_decision_owner or ""}) - {"", row.task_id}


def awaited_cards(row: RoomTaskRow) -> set[str]:
    return named_cards(row) & set(row.depends_on or [])


async def awaited_finished(s: AsyncSession, row: RoomTaskRow) -> bool:
    """A named card finished after this wait began. The caller checks the other dependencies."""
    if not (awaited := awaited_cards(row)):
        return False
    event = RoomTaskEventRow
    wait = await s.scalar(select(event).where(
        event.room == row.room, event.task_id == row.task_id, event.kind == "waiting",
    ).order_by(event.id.desc()).limit(1))
    if wait is None or (wait.fencing_token, wait.text) != (row.fencing_token, row.waiting_reason):
        return False
    done = await s.scalar(select(func.max(event.id)).where(
        event.room == row.room, event.task_id.in_(awaited), event.kind == "done"))
    return done is not None and done > wait.id


async def wait_hint(s: AsyncSession, row: RoomTaskRow) -> str | None:
    """What the holder has to correct for the wait to end with its event."""
    task = RoomTaskRow
    found = (await s.execute(select(task.task_id, task.status).where(
        task.room == row.room, task.task_id.in_(named_cards(row)), visible(task.room, task.task_id),
    ).order_by(task.task_id))).all()
    loose = [key for key, status in found
             if status not in ("done", "cancelled") and key not in (row.depends_on or [])]
    if loose:
        return (f"В причине названа карточка {', '.join(loose)}, но её нет в depends_on. "
                "Добавьте её туда, иначе ожидание кончится только по сроку.")
    if found and all(status == "done" for _, status in found):
        return f"Карточка {', '.join(key for key, _ in found)} уже закончена. Проверьте, нужно ли ещё ждать."
    return None
