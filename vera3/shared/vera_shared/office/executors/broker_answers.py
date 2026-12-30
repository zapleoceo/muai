"""Версии ответов, которые серверный исполнитель получил в задании прогона."""
from __future__ import annotations

from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.room.question_view import load_questions, question_dict

ANSWER_CHANGED = "answer_changed"
ANSWER_REWORK = "Владелец уточнил ответ после постановки прогона. Доработай ветку с учётом нового ответа."


class AnswerChanged(RuntimeError):
    """Под арендой проверено, что остался ответ, которого исполнитель не подтвердил."""


async def run_answers(s: AsyncSession, row: RoomTaskRow) -> tuple[dict[str, Any], ...]:
    return tuple({"qid": q.qid, "answer_id": answers[-1].id, "question": q.question,
                  "answers": question_dict(q, answers)["answers"]}
                 for q, answers in await load_questions(s, row.room, row.task_id)
                 if q.status == "answered" and answers)


async def answer_pending(s: AsyncSession, room: str, task_id: str) -> bool:
    q = RoomTaskQuestionRow
    return bool(await s.scalar(select(exists().where(q.room == room, q.task_id == task_id,
                                                     q.status == "answered"))))
