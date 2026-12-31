"""Who gets an executor's question first. Code without a model, the same for the dashboard and for the bot."""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.areas import PERSONAL, area_of, load_rules
from vera_shared.office.full_brief import whole_step
from vera_shared.office.pm_consent import asks_approval, question_needs_owner
from vera_shared.office.pm_engine import WITH_JIRA, WITH_OWNER, WITH_PM, WITH_PRIVATE
from vera_shared.office.question_matter import owner_at_once, owner_only
from vera_shared.office.technical_question import technical_route
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.voice_help.policy import AGENT as VOICE


def jira_only(task: Any) -> bool:
    """A card of the work contour: its questions are settled in Jira, a voice confirmation too. Office shows only that
    there is one: no message, no model, no copy of the text. Needs task_id, project, refs and paths."""
    return (is_jira_only(task.project, task.task_id) or area_of(task, load_rules()) != PERSONAL or inbox_project_key(task.project) in {"itstep", "sinos"}
            or any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ()))


async def in_jira(db: AsyncSession) -> list[int]:
    """Open questions that nobody in Office may get. Read before every hand-over: a card may get its Jira ref later."""
    rows = await db.execute(
        select(Question.qid, Task.task_id, Task.project, Task.refs, Task.paths)
        .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id)).where(Question.status == "open"))
    return [row.qid for row in rows if jira_only(row)]


async def first_responder(db: AsyncSession, task: Task, question: Question) -> str:
    """Only a plain project question may reach the PM model.

    A word about money or access only keeps the question from the model. Duet and DOT read it first, and
    `agent_answer` does not let them decide such a matter for the owner. The same goes for a kind of the
    owner named by the executor (`decision_kind`) and for a card that waits for the owner: the wait alone proves nothing.
    Only a step named on a card from an outsider goes to the owner at once.
    """
    if jira_only(task):
        return WITH_JIRA
    named = owner_wait(task)
    if (question.asked_by == VOICE or asks_approval(question.question, named=named)
            or await owner_at_once(db, task, question)):
        return WITH_OWNER
    if technical_route(question.question):
        return WITH_PRIVATE
    ours = (is_personal(task) or named or await owner_only(db, question) or question_needs_owner(
        question.question, task.title, await whole_step(db, task.room, task.task_id, task.next_action)))
    return WITH_PRIVATE if ours else WITH_PM
