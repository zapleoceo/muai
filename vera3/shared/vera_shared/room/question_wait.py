"""An expired pickup wait keeps the owner question open and its answer deliverable."""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskQuestionRow


@lru_cache(maxsize=8)
def question_requeued(question: Any) -> Any:
    """The pickup wait ended after this question; its answer remains welcome.

    Built once per table class: every board read asks for it several times."""
    event, asked = RoomTaskEventRow, aliased(RoomTaskEventRow)
    origin = select(asked.id).where(
        asked.room == question.room, asked.task_id == question.task_id,
        asked.kind == "question", asked.data["qid"].as_integer() == question.qid,
    ).order_by(asked.id.desc()).limit(1).correlate(question).scalar_subquery()
    requeued = exists().where(
        event.room == question.room, event.task_id == question.task_id,
        event.kind == "watchdog_action", event.source_kind == "service",
        event.data["action"].as_string() == "pm_requeue", event.at >= question.asked_at,
        event.id > func.coalesce(origin, 0),
    ).correlate(question)
    return (question.asked_by != "pm") & requeued


def question_waiting(room: Any, task_id: Any) -> Any:
    """An open question holds pickup until PM returns its card, without closing the question."""
    q = RoomTaskQuestionRow
    return exists().where(
        q.room == room, q.task_id == task_id, q.status == "open", ~question_requeued(q),
    )
