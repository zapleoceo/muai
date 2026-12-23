"""Карточка, ради которой роль вызвала модель: для квитанции расхода."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office.intake_common import office_room


async def card_of(row: dict[str, Any]) -> dict[str, str]:
    """Room and task from the payload or from its question. Without a recorded link the receipt stays without a card."""
    payload = (row.get("data") or {}).get("payload") or {}
    if isinstance(task_id := payload.get("task_id"), str) and task_id:
        return {"room": payload.get("room") or office_room(), "task_id": task_id}
    if not isinstance(qid := payload.get("qid"), int):
        return {}
    try:
        async with get_session() as db:
            found = (await db.execute(select(Question.room, Question.task_id).where(Question.qid == qid))).one_or_none()
    except (SQLAlchemyError, OSError):  # accounting never stops the role
        return {}
    return {"room": found.room, "task_id": found.task_id} if found else {}
