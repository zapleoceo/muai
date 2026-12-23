"""An agent answers a question through the owner MCP. It is written under the agent's name, never as the owner.

The name comes from the signed envelope of the call (`pult_bridge.ACTOR`), not from the request.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office import pm_engine
from vera_shared.office.pm_consent import asks_approval, question_needs_owner
from vera_shared.pult_bridge import ACTOR, SEAT
from vera_shared.room import questions
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.room.task_store import _locked
from vera_shared.voice_help.policy import AGENT as VOICE

REFUSED = ("Этот вопрос решает только Дима: деньги, доступы, сообщения другим людям, необратимое или его согласие. "
           "Он отвечает сам в Пульте или в Telegram. Ответ агента не записан, вопрос остаётся открытым. "
           "DOT передаёт свой instance, без него он обычный исполнитель.")
OWN = ("Автор не отвечает на свой вопрос. Другая сессия той же учётной записи передаёт свой instance. "
       "Ненужный вопрос автор снимает сам.")
PRIVATE = "На вопрос личной карточки отвечают только DOT и Claude Duet. DOT передаёт свой instance."


def caller() -> str | None:
    """The agent behind the current request. None: the owner's own login."""
    actor = ACTOR.get()
    return actor.removeprefix("hub/") if actor else None


async def _own(db: AsyncSession, question: Question, agent: str, seat: dict[str, str]) -> bool:
    """Whether the author answers himself. Sessions share an account, so another one must prove that it is another."""
    if agent != question.asked_by:
        return False
    event = (await db.execute(select(Event.session, Event.data).where(
        Event.room == question.room, Event.task_id == question.task_id, Event.kind == "question",
        Event.data["qid"].as_integer() == question.qid).limit(1))).first()
    asked = (event.data or {}).get("instance_id") if event else None
    return (not asked or not seat.get("instance") or asked == seat["instance"]
            or bool(event.session) and event.session == seat.get("session"))


async def submit(room: str, task_id: str, qid: int, text: str, agent: str) -> None:
    if agent == pm_engine.PM or not pm_engine.stand_in(agent):
        raise questions.QuestionState(REFUSED)  # a client name that would read as somebody else
    seat = SEAT.get() or {}
    curator = private_recipient(agent, seat.get("session"))
    async with get_session() as db:
        task = await _locked(db, room, task_id)
        question = await db.get(Question, qid, with_for_update=True)
        if task and question and (question.room, question.task_id) == (room, task_id):
            if is_personal(task) and not curator:
                raise questions.QuestionState(PRIVATE)
            if await _own(db, question, agent, seat):
                raise questions.QuestionState(OWN)
            mark = await db.get(Item, (pm_engine.MARK, str(qid)))
            # Duet and DOT decide what only sounds like a matter of the owner. The wide word list is for the others.
            matter = (asks_approval(question.question) if curator
                      else question_needs_owner(question.question, task.title, task.next_action))
            if (matter or question.asked_by == VOICE or owner_wait(task) or mark and mark.body.get("owner_only")
                    or await db.scalar(select(pm_engine.confirmation()).where(Question.qid == qid))):
                raise questions.QuestionState(REFUSED)
        await questions.answer(room=room, task_id=task_id, qid=qid, text=text, by=agent, s=db)
