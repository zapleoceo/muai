"""An agent answers a question: any agent through the owner MCP, Duet and DOT also by a reply in Room.

Nothing here is the only way to the owner. A refusal leaves the question open, and `question_handoff.route_next`
gives it to him by the deadline when Duet and DOT are silent, have no session or have used up their limits.

It is written under the agent's name, never as the owner. The name comes from the signed envelope of the call
(`pult_bridge.ACTOR`) or from the token of the Room client, not from the request.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office import pm_engine
from vera_shared.office.full_brief import whole_step
from vera_shared.office.pm_consent import owner_decides, question_needs_owner
from vera_shared.office.question_matter import named, owner_only
from vera_shared.office.technical_question import protected_decision, technical_route
from vera_shared.pult_bridge import ACTOR, SEAT
from vera_shared.room import questions
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.room.task_store import _locked
from vera_shared.voice_help.policy import AGENT as VOICE

#: Minutes after which the silence of Duet and DOT brings a question to the owner: the request and one repeat.
_DEADLINE = int(2 * pm_engine.PRIVATE_WINDOW.total_seconds() // 60)
REFUSED = ("Этот вопрос решает только Дима: доступы, необратимое или его согласие. "
           "Он отвечает сам в Пульте или в Telegram. Ответ агента не записан, вопрос остаётся открытым. "
           "Ждать Дуэта или DOT для этого не нужно: если они молчат, вопрос обычной карточки сам уходит владельцу "
           f"в Telegram через {_DEADLINE} минут после просьбы к ним. Раньше его передаёт Дуэт или DOT ответом в Room "
           "на просьбу с этим вопросом: status=blocked, причина и свой instance.")
OWN = ("Автор не отвечает на свой вопрос. Другая сессия той же учётной записи передаёт свой instance. "
       "Ненужный вопрос автор снимает сам.")
UNVERIFIED = ("Ответ не записан: раньше срока вопрос закрывает или передаёт владельцу только сессия DOT. "
              "Передай свой instance из hello. Без этого вопрос обычной карточки уйдёт владельцу сам по сроку.")
ANOTHER = ("Ответ не записан: закрыть или передать вопрос раньше срока можно только ответом на просьбу о нём, адресованную "
           "твоей учётной записи, dot или claude-duet, с task_id той же карточки или без него. Без такого ответа вопрос "
           "обычной карточки уйдёт владельцу сам по сроку.")
NOT_LEAD = ("Ответ не записан: на эту просьбу отвечает только дежурный, которому она адресована, со своим instance из hello "
            "и с task_id той же карточки или без него.")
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
            or (bool(event.session) and event.session == seat.get("session")))


async def card_of(room: str, qid: int) -> str | None:
    async with get_session() as db:
        return await db.scalar(select(Question.task_id).where(Question.room == room, Question.qid == qid))


async def submit(room: str, task_id: str, qid: int, text: str, agent: str) -> None:
    async with get_session() as db:
        await submit_in(db, room, task_id, qid, text, agent, SEAT.get() or {})


async def submit_in(db: AsyncSession, room: str, task_id: str, qid: int, text: str, agent: str,
                    seat: dict[str, str]) -> None:
    """Join the transaction of the caller. An error leaves nothing written if he does not commit after it."""
    if agent == pm_engine.PM or not pm_engine.stand_in(agent):
        raise questions.QuestionState(REFUSED)  # a client name that would read as somebody else
    curator = private_recipient(agent, seat.get("session"))
    task = await _locked(db, room, task_id)
    question = await db.get(Question, qid, with_for_update=True)
    if task and question and (question.room, question.task_id) == (room, task_id):
        if is_personal(task) and not curator:
            raise questions.QuestionState(PRIVATE)
        if await _own(db, question, agent, seat):
            raise questions.QuestionState(OWN)
        mark = await db.get(Item, (pm_engine.MARK, str(qid)))
        # Duet and DOT decide what only sounds like a matter of the owner. The wide word list is for the others.
        matter = (owner_decides if curator else question_needs_owner)(
            question.question, task.title, await whole_step(db, room, task_id, task.next_action))
        if (matter or question.asked_by == pm_engine.PM and (
                protected_decision(question.question) or (await named(db, question)) - {"work"})
                or question.asked_by == VOICE or owner_wait(task) or await owner_only(db, question) or (mark and mark.body.get("owner_only")
                    and not (curator and technical_route(question.question)))
                or await db.scalar(select(pm_engine.confirmation()).where(Question.qid == qid))):
            raise questions.QuestionState(REFUSED)
    await questions.answer(room=room, task_id=task_id, qid=qid, text=text, by=agent, s=db)
