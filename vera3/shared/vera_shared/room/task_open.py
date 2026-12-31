"""Заведение задачи комнаты без аренды (`open_task`)."""
from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.jira_only import require_not_jira_only
from vera_shared.room.privacy import initial_mark
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import ASSIGNED, validate_open_fields
from vera_shared.room.task_store import _locked
from vera_shared.room.task_view import task_dict


async def open_task(*, room: str, task_id: str, agent: str, title: str | None,
                    paths: list[str] | None, project: str | None = None,
                    priority: int | None = None, auto_pickup: bool | None = None,
                    depends_on: list[str] | None = None, next_action: str | None = None,
                    refs: list[dict[str, Any]] | None = None,
                    responsible: str | None = None, waiting_reason: str | None = None,
                    require_assignment: bool = False) -> tuple[dict[str, Any], bool]:
    """(задача, created). Существующая возвращается как есть, поля очереди не меняются."""
    async with get_session() as db:
        return await open_in_session(
            db, room=room, task_id=task_id, agent=agent, title=title, paths=paths,
            project=project, priority=priority, auto_pickup=auto_pickup, depends_on=depends_on,
            next_action=next_action, refs=refs, responsible=responsible,
            waiting_reason=waiting_reason, require_assignment=require_assignment)


async def open_in_session(
    db: AsyncSession, *, room: str, task_id: str, agent: str,
    title: str | None = None, paths: list[str] | None = None,
    project: str | None = None, priority: int | None = None, auto_pickup: bool | None = None,
    depends_on: list[str] | None = None, next_action: str | None = None,
    refs: list[dict[str, Any]] | None = None, responsible: str | None = None,
    waiting_reason: str | None = None, require_assignment: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Write the card and its created event in the caller's transaction.

    The caller commits or rolls back the entire unit, including any source linkage.
    """
    row = await _locked(db, room, task_id)
    if row is not None:
        return task_dict(row), False
    require_not_jira_only(project, task_id)  # только новая карточка: старые читаются как раньше
    extra = validate_open_fields(
        task_id, project=project, priority=priority, auto_pickup=auto_pickup,
        depends_on=depends_on, next_action=next_action, refs=refs,
        responsible=responsible, waiting_reason=waiting_reason,
        require_assignment=require_assignment)
    personal = await initial_mark(db, extra.get("project"), task_id, extra.get("refs"))
    # A concurrent opener may win after the empty SELECT. A unique conflict
    # must not invalidate the caller's transaction or emit a second event.
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    row = (await db.execute(
        insert(RoomTaskRow).values(room=room, task_id=task_id, title=title, created_by=agent,
                                   status="open", fencing_token=0, paths=paths or [], personal=personal,
                                   brief=extra.get("next_action"), **extra)
        .on_conflict_do_nothing(index_elements=["room", "task_id"])
        .returning(RoomTaskRow)
    )).scalar_one_or_none()
    if row is None:
        winner = await _locked(db, room, task_id)
        if winner is None:
            raise RuntimeError("concurrent task disappeared, retry the transaction")
        return task_dict(winner), False
    explicit = {"assigned_to": row.responsible} if row.waiting_reason == ASSIGNED else None
    if auto_pickup is False:
        explicit = {**(explicit or {}), "auto_pickup": False}
    await record_event(db, room=room, task_id=task_id, kind="created", agent=agent, text=title,
                       data=explicit)
    return task_dict(row), True
