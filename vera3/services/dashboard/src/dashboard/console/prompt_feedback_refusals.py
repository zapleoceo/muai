"""Reads the verdicts of ОТК that returned the work: the kind and the topics of the reason only."""
from __future__ import annotations

from sqlalchemy import and_, select
from vera_shared.db.models_room import RoomTaskEventRow as Change
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES
from vera_shared.room.personal import is_personal

from dashboard.console.prompt_feedback_rows import (
    QA_REJECTED,
    _row,
    _source_ids,
    _task_link,
    _topics,
)

_QA_LABEL = "ОТК отклонил работу"


async def _refusals(db, room, start, end, links):
    """Verdicts of ОТК that returned the work. A technical refusal judged nothing and is left out."""
    rows = []
    verdicts = await db.execute(select(Change.id, Change.task_id, Change.at, Change.data,
                                        Task.project, Task.personal, Task.title, Task.refs)
        .join(Task, and_(Task.room == Change.room, Task.task_id == Change.task_id))
        .where(Change.room == room, Change.kind == QA_REJECTED, Change.at >= start, Change.at < end)
        .order_by(Change.id))
    for verdict in verdicts:
        data = verdict.data or {}
        review = data.get("review")
        if (not isinstance(review, str) or not review.strip() or is_personal(verdict)
                or inbox_project_key(verdict.project) in {"sim", "veranda"}):
            continue
        developer = data.get("developer")
        agent = developer if developer in ROLES or developer in ROLE_BY_TOOL else "pm"
        key = f"qa-{verdict.id}"
        links[key] = _source_ids(verdict.task_id, verdict.refs)
        # The review may quote code, paths or the card. Only the topics of its reason leave the card.
        rows.append(_row(key, verdict.at, QA_REJECTED, verdict.project, agent,
                         f"{_QA_LABEL} · {_topics(verdict.title or '')}".strip(" ·"),
                         f"{_QA_LABEL} · {_topics(review)}".strip(" ·"), _task_link(room, verdict.task_id)))
    return rows
