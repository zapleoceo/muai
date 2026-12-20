"""Проверка и атомарное применение показанных владельцу отмен из OFFICE_SCOPE_V1."""
from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import _lock_room
from vera_shared.room.owner_task_actions import cancel_locked_by_owner
from vera_shared.room.tasks import TaskBusy

from dashboard.console import protected
from dashboard.office_scope_record import SCOPE_PREFIX, _latest_scope_record

_CLOSED = ("done", "cancelled")


class PendingItem(BaseModel):
    room: str
    task_id: str
    title: str
    project: str | None
    status: str
    source: str
    updated_at: str
    writable: bool


class PendingCancellations(BaseModel):
    """`scope_id` — запись dot, по которой строится список; `None` — сверка не загружена (охват неизвестен)."""
    scope_id: str | None
    count: int
    items: list[PendingItem]


class ApplyResult(BaseModel):
    cancelled: int


async def _pending_record(s: AsyncSession) -> tuple[str | None, dict[tuple[str, str], str]]:
    rows = list((await s.execute(select(RoomMessageRow).where(
        RoomMessageRow.room == "main", RoomMessageRow.from_agent == "dot",
        RoomMessageRow.to_agent == "office-dashboard",
        RoomMessageRow.task_id.is_(None), RoomMessageRow.status == "info",
        RoomMessageRow.body.startswith(SCOPE_PREFIX),
    ).order_by(RoomMessageRow.id.desc()).limit(1))).scalars().all())
    record = _latest_scope_record(rows)
    if record is None:
        return None, {}
    return record[0].message_id, record[1][0]


def _tasks(task_ids: list[str]) -> Select[tuple[RoomTaskRow]]:
    return select(RoomTaskRow).where(
        RoomTaskRow.room == "main", RoomTaskRow.task_id.in_(task_ids)
    ).order_by(RoomTaskRow.task_id)


async def load_pending() -> tuple[str | None, list[tuple[RoomTaskRow, str]]]:
    """Битая новейшая запись означает неизвестный охват, прежняя не используется."""
    async with get_session() as s:
        revision, pending = await _pending_record(s)
        if not pending:
            return revision, []
        rows = (await s.execute(_tasks([task_id for _, task_id in pending]))).scalars().all()
        return revision, [(row, pending[(row.room, row.task_id)]) for row in rows
                          if (row.room, row.task_id) in pending and row.status not in _CLOSED]


async def pending_view() -> PendingCancellations:
    scope_id, pending = await load_pending()
    items = [PendingItem(room=r.room, task_id=r.task_id, title=redact_view(r.title or r.task_id),
                         project=redact_view(r.project) if r.project else None, status=r.status,
                         source=source, updated_at=r.updated_at.isoformat(),
                         writable=not protected.is_protected_task(r.project, r.task_id))
             for r, source in sorted(pending, key=lambda pair: pair[0].task_id)]
    return PendingCancellations(scope_id=scope_id, count=len(items), items=items)


async def apply_pending(revision: str, shown: dict[str, str]) -> ApplyResult:
    """Lock tasks in order, then share the publisher's lock until commit."""
    async with get_session() as s:
        rows = (await s.scalars(_tasks(list(shown)).with_for_update())).all()
        await _lock_room(s, "main")
        current, pending = await _pending_record(s)
        if current != revision or not shown or len(rows) != len(shown):
            raise TaskBusy("scope changed")
        for row in rows:
            source = pending.get((row.room, row.task_id))
            if (not source or row.status in _CLOSED or row.updated_at.isoformat() != shown[row.task_id]
                    or protected.is_protected_task(row.project, row.task_id)):
                raise TaskBusy("task changed")
            await cancel_locked_by_owner(s, row, reason=f"Отмена владельца по решению {source}", via="console")
    return ApplyResult(cancelled=len(rows))
