"""Who gets an executor's question first. Code without a model, the same for the dashboard and for the bot."""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.areas import PERSONAL, area_of, load_rules
from vera_shared.office.pm_consent import asks_approval, question_needs_owner
from vera_shared.office.pm_engine import WITH_JIRA, WITH_OWNER, WITH_PM, WITH_PRIVATE
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.voice_help.policy import AGENT as VOICE


def _work(task: Any) -> bool:
    """The card belongs to the work contour, whose data stays out of Office. Needs task_id, project, refs and paths."""
    return (is_jira_only(task.project, task.task_id) or area_of(task, load_rules()) != PERSONAL or inbox_project_key(task.project) in {"itstep", "sinos"}
            or any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ()))


def jira_only(task: Any, asked_by: str) -> bool:
    """The question is settled in Jira. Office shows only that it exists: no message, no model, no copy of the text.

    A voice confirmation asks who spoke, so it stays with the owner.
    """
    return asked_by != VOICE and _work(task)


async def in_jira(db: AsyncSession) -> list[int]:
    """Open questions that nobody in Office may get. Read before every hand-over: a card may get its Jira ref later."""
    rows = await db.execute(
        select(Question.qid, Question.asked_by, Task.task_id, Task.project, Task.refs, Task.paths)
        .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id)).where(Question.status == "open"))
    return [row.qid for row in rows if jira_only(row, row.asked_by)]


def first_responder(task: Task, question: Question) -> str:
    """Only a plain project question may reach the PM model.

    A word about money or access only keeps the question from the model. Duet and DOT read it first, and
    `agent_answer` does not let them decide such a matter for the owner. The same goes for a card that waits for the
    owner: the wait alone proves nothing.
    """
    if jira_only(task, question.asked_by):
        return WITH_JIRA
    named = owner_wait(task)
    if question.asked_by == VOICE or asks_approval(question.question, named=named):
        return WITH_OWNER
    ours = is_personal(task) or named or question_needs_owner(question.question, task.title, task.next_action)
    return WITH_PRIVATE if ours else WITH_PM
