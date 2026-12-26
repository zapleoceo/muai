"""Какие карточки сейчас свободны: одно чтение на процесс для ожидающих room_inbox_wait.

Это только повод проверить выдачу. Можно ли карточку взять этой сессии, решает `task_queue`.
"""
from __future__ import annotations

from sqlalchemy import or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.queue_filters import _no_live_lease, _not_waiting, _unresolved_question
from vera_shared.room.review_guard import review_condition
from vera_shared.timeutil import utc_naive_now

#: (карточка, для кого): None — для любого, иначе имя сессии, которой она назначена без автоподбора.
Card = tuple[str, str | None]


async def free_cards(room: str) -> set[Card]:
    now = utc_naive_now()
    async with get_session() as s:
        rows = (await s.execute(select(
            Task.task_id, Task.auto_pickup, Task.responsible, Task.depends_on).where(
                Task.room == room, Task.status == "open", Task.recovery_hold.is_(False),
                Task.pending_handoff_to.is_(None), _no_live_lease(now), _not_waiting(now),
                or_(Task.auto_pickup.is_(True), Task.responsible.is_not(None)),
                ~_unresolved_question(), ~review_condition()))).all()
        needed = {dep for row in rows for dep in row.depends_on or []}
        done = set((await s.scalars(select(Task.task_id).where(
            Task.room == room, Task.task_id.in_(needed), Task.status == "done"))).all()) if needed else set()
    return {(row.task_id, None if row.auto_pickup else row.responsible)
            for row in rows if done.issuperset(row.depends_on or [])}
