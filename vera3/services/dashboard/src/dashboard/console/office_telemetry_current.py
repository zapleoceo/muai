"""Текущий срез очереди Офиса: карточки доски, входящие и вопросы; только числа, без текстов."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.batch_stages import batch_now, reserved
from vera_shared.room.stall_scope import excluded_projects, off_board
from vera_shared.room.task_status import FINAL_STATUSES

from dashboard.console.office_telemetry_states import (
    _clarifications,
    _inbox_state,
    _paused,
    _questions,
    _task_origins,
    _task_state,
)
from dashboard.console.office_telemetry_timing import agent_label

_FINAL = FINAL_STATUSES


def _scope(room: str):
    return select(
        Task.task_id,
        Task.created_at,
        Task.updated_at,
        Task.status,
        Task.project,
        Task.refs,
        Task.priority,
        Task.lease_holder.label("holder"),
        Task.lease_until.label("until"),
        Task.fencing_token.label("fence"),
        Task.waiting_until,
        Task.waiting_decision_owner,
        Task.recovery_hold,
        Task.room,
        batch_now(Task).label("batch"),
    ).where(Task.room == room)


async def _tasks(db: AsyncSession, room: str, start: datetime | None) -> list[Any]:
    query = _scope(room)
    active = Task.status.not_in(_FINAL)
    query = query.where(
        active if start is None else or_(active, Task.updated_at >= start)
    )
    excluded = excluded_projects()
    return [
        row
        for row in (await db.execute(query)).all()
        if not off_board(row.task_id, row.project, row.refs, excluded)
    ]


async def _current(
    db: AsyncSession, room: str, now: datetime, tasks: list[Any]
) -> dict[str, Any]:
    active = [task for task in tasks if task.status not in _FINAL]
    active_ids = {task.task_id for task in active}
    task_questions, room_groups = await _questions(db, room, active_ids)
    paused, snoozed = await _paused(db, room, now, active_ids)
    origins = await _task_origins(db, room)
    inbox_questions, inbox_groups = await _clarifications(db, room)
    inbox_rows = (
        await db.execute(
            select(
                Inbox.source_ref,
                Inbox.source_kind,
                Inbox.status,
                Inbox.reaction,
                Inbox.decision,
                Inbox.task_id,
            ).where(
                or_(
                    Inbox.status.in_(("new", "deciding")),
                    Inbox.reaction == "needs_owner",
                    Inbox.decision == "pending",
                    (Inbox.source_kind == "event")
                    & Inbox.source_ref.in_(tuple(inbox_questions)),
                )
            )
        )
    ).all()
    # The receipt remains in the flow, but a linked task owns the obligation.
    # The mirror's unique (source_kind, source_ref) is the stable receipt key.
    inbox = Counter(
        state
        for row in inbox_rows
        if not row.task_id
        and not (row.source_kind == "event" and row.source_ref in origins)
        and (state := _inbox_state(row, inbox_questions))
    )
    waiting = await reserved(db, ((task, task.batch) for task in active), now)
    task_states = Counter(
        _task_state(
            t, now, task_questions.get(t.task_id, set()), t.task_id in paused, t.task_id in snoozed, waiting
        )
        for t in active
    )
    priority = Counter(
        str(t.priority) if t.priority in (0, 1, 2, 3) else "unknown" for t in active
    )
    by_agent: dict[str, Counter[str]] = defaultdict(Counter)
    for actor, state, count in [*room_groups, *inbox_groups]:
        by_agent[agent_label(actor)][state] += count
    return {
        "inbox": {"total": sum(inbox.values()), "states": dict(inbox)},
        "tasks": {
            "total": len(active),
            "states": dict(task_states),
            "priorities": dict(priority),
        },
        "questions": [
            {"agent": agent, "open": stat["open"], "answered": stat["answered"]}
            for agent, stat in sorted(
                by_agent.items(), key=lambda t: (-sum(t[1].values()), t[0])
            )
        ],
    }
