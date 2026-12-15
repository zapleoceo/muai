"""SQL ветки обычных писем: проекты комнаты, кандидат по допуску, вопрос владельцу."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office.mail_intake.repository import AGENT, ROOM
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.project_key import BadProjectKey
from vera_shared.room.messages import add_message
from vera_shared.room.questions import OWNER, question_message_id
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

PROJECT_WINDOW = timedelta(days=90)
MAX_PROJECTS = 25


async def recent_projects(s: AsyncSession, now: datetime) -> list[str]:
    """Проекты живых карточек комнаты за окно — единственный контекст проектов для модели."""
    rows = (await s.execute(
        select(RoomTaskRow.project, func.count()).where(
            RoomTaskRow.room == ROOM, RoomTaskRow.project.is_not(None),
            RoomTaskRow.created_at >= now - PROJECT_WINDOW)
        .group_by(RoomTaskRow.project).order_by(func.count().desc()).limit(MAX_PROJECTS)
    )).all()
    return [str(p) for p, _ in rows if p and str(p).strip()]


async def candidates(s: AsyncSession, project: str | None) -> frozenset[str]:
    """Исполнители проекта по текущему допуску; нет допуска — пусто, решает владелец."""
    if not project:
        return frozenset()
    try:
        return policy_repo.principals_of(await policy_repo.current_grant(s, ROOM, project))
    except BadProjectKey:
        return frozenset()


async def ask_owner(s: AsyncSession, row: RoomTaskRow, question: str, now: datetime) -> int:
    """Как `questions.ask`, но в транзакции приёма и без аренды: карточка уходит владельцу."""
    q = RoomTaskQuestionRow(room=row.room, task_id=row.task_id, asked_by=AGENT,
                            question=question, status="open")
    s.add(q)
    await s.flush()
    row.status, row.owner, row.updated_at = "blocked", OWNER, now
    await record_event(s, room=row.room, task_id=row.task_id, kind="question", agent=AGENT,
                       fencing_token=row.fencing_token, text=question, data={"qid": q.qid},
                       source_kind=SERVICE)
    await add_message(s, room=row.room, message_id=question_message_id(q.qid), from_agent=AGENT,
                      task_id=row.task_id, status="question",
                      body=f"[вопрос #{q.qid} по {row.task_id}] {question}")
    return q.qid
