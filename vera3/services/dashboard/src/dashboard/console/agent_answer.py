"""An agent answers a question through the owner MCP. It is written under the agent's name, never as the owner.

The name comes from the signed envelope of the call (`pult_bridge.ACTOR`), not from the request.
"""
from __future__ import annotations

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office import pm_engine
from vera_shared.office.pm_consent import question_needs_owner
from vera_shared.pult_bridge import ACTOR
from vera_shared.room import questions
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.task_store import _locked
from vera_shared.voice_help.policy import AGENT as VOICE

REFUSED = ("Этот вопрос решает только Дима: деньги, доступы, сообщения другим людям, необратимое или его согласие. "
           "Он отвечает сам в Пульте или в Telegram. Ответ агента не записан, вопрос остаётся открытым.")


def caller() -> str | None:
    """The agent behind the current request. None: the owner's own login."""
    actor = ACTOR.get()
    return actor.removeprefix("hub/") if actor else None


async def submit(room: str, task_id: str, qid: int, text: str, agent: str) -> None:
    if agent == pm_engine.PM or not pm_engine.stand_in(agent):
        raise questions.QuestionState(REFUSED)  # a client name that would read as somebody else
    async with get_session() as db:
        task = await _locked(db, room, task_id)
        question = await db.get(Question, qid, with_for_update=True)
        if task and question and (question.room, question.task_id) == (room, task_id):
            mark = await db.get(Item, (pm_engine.MARK, str(qid)))
            if (question.asked_by == VOICE or owner_wait(task) or mark and mark.body.get("owner_only")
                    or await db.scalar(select(pm_engine.confirmation()).where(Question.qid == qid))
                    or question_needs_owner(question.question, task.title, task.next_action)):
                raise questions.QuestionState(REFUSED)
        await questions.answer(room=room, task_id=task_id, qid=qid, text=text, by=agent, s=db)
