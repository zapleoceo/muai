"""Who gets an executor's question first. Code without a model, the same for the dashboard and for the bot."""
from __future__ import annotations

from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.areas import PERSONAL, area_of, load_rules
from vera_shared.office.pm_consent import asks_approval, question_needs_owner
from vera_shared.office.pm_engine import WITH_OWNER, WITH_PM, WITH_PRIVATE
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.voice_help.policy import AGENT as VOICE


def _work(task: Task) -> bool:
    """The card belongs to the work contour, whose data stays out of Office."""
    return (area_of(task, load_rules()) != PERSONAL or inbox_project_key(task.project) in {"itstep", "sinos"}
            or any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ()))


def first_responder(task: Task, question: Question) -> str:
    """Only a plain project question may reach the PM model.

    A word about money or access only keeps the question from the model. Duet and DOT read it first, and
    `agent_answer` does not let them decide such a matter for the owner. The same goes for a card that waits for the
    owner: the wait alone proves nothing.
    """
    named = owner_wait(task)
    if question.asked_by == VOICE or _work(task) or asks_approval(question.question, named=named):
        return WITH_OWNER
    ours = is_personal(task) or named or question_needs_owner(question.question, task.title, task.next_action)
    return WITH_PRIVATE if ours else WITH_PM
