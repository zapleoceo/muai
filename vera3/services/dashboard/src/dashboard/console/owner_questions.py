"""Owner questions for the desktop, without loading every task's journal and estimates."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, tuple_
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskQuestionRow
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console.contracts import OwnerQuestion, OwnerQuestions
from dashboard.console.waits import asks_owner
from dashboard.tasks_service import load_open


async def owner_questions(now: datetime | None = None) -> OwnerQuestions:
    # Match board order (me then work, each sorted in tasks_service), and the
    # desktop's existing asks_owner/card status=open filter. Do not infer an
    # owner question from the presence of a question alone.
    active = await load_open(now or utc_naive_now())
    cards = {(i.row.room, i.row.task_id): i.row for i in active if asks_owner(i)}
    if not cards:
        return OwnerQuestions(items=[])
    q = RoomTaskQuestionRow
    async with get_session() as s:
        questions = (await s.scalars(select(q).where(
            tuple_(q.room, q.task_id).in_(list(cards)), q.status == "open"
        ).order_by(q.qid))).all()
    # Reproduce each card's qid ordering, independent of ordering by room in SQL.
    by_card: dict[tuple[str, str], list[OwnerQuestion]] = {key: [] for key in cards}
    for question in questions:
        key = (question.room, question.task_id)
        card = cards[key]
        by_card[key].append(OwnerQuestion(
            room=card.room, task_id=card.task_id,
            title=(redact_view(card.title) or card.task_id) if card.title else card.task_id,
            qid=question.qid, asked_by=question.asked_by,
            question=redact_view(question.question), asked_at=question.asked_at,
        ))
    return OwnerQuestions(items=[q for rows in by_card.values() for q in rows])
