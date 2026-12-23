"""A question goes to Duet and DOT. Shared by the dashboard, where PM works, and the bot, which watches the deadlines.

Every step runs under the lock of the question, so the mark and the messages are written once by one of them.
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.office.intake_common import office_room
from vera_shared.room.messages import add_message
from vera_shared.room.questions import question_message_id
from vera_shared.timeutil import utc_naive_now

REPEATED = "repeated_at"


async def _request(db: AsyncSession, question: Question, *, repeat: bool = False) -> None:
    """The question itself is in the card. Its text is not repeated: the matter may be private."""
    for principal, name in pm_engine.PRIVATE_RECIPIENTS.items():
        if principal == question.asked_by:
            continue
        await add_message(
            db, room=question.room, task_id=question.task_id, from_agent=pm_engine.PM, to_agent=principal,
            message_id=pm_engine.request_id(question.qid, principal, repeat=repeat), status="question",
            in_reply_to=question_message_id(question.qid),
            body=(f"{name}, {'вопрос ещё открыт, ' if repeat else ''}реши вопрос №{question.qid} карточки "
                  f"{question.task_id}. Рабочее и техническое решай сам: ответь {question.asked_by} в карточке, автор "
                  "снимет вопрос и продолжит. Нет доступа или ресурса — найди исполнителя, у которого они есть. "
                  "Деньги, выдачу прав, сообщения другим людям и необратимое решает только Дима. Если без его решения "
                  f"продолжить нельзя, ответь на это сообщение со status={pm_engine.CONFIRMS} и напиши причину: вопрос "
                  "уйдёт ему вместе с ней. Без такого ответа вопрос остаётся у вас."))


async def to_curators(db: AsyncSession, question: Question, *, owner_only: bool = False) -> None:
    """Join the transaction that holds the lock of the question. Does nothing if PM no longer has it."""
    mark = await db.get(Item, (pm_engine.MARK, str(question.qid)), populate_existing=True)
    if mark and mark.body["state"] != pm_engine.WITH_PM:
        return
    if not mark:
        mark = Item(kind=pm_engine.MARK, id=str(question.qid))
        db.add(mark)
    mark.body = {"id": str(question.qid), "state": pm_engine.WITH_PRIVATE, "task_id": question.task_id,
                 "at": datetime.now(UTC).isoformat(timespec="seconds"), "until": pm_engine.private_until(utc_naive_now()),
                 "owner_only": owner_only}
    await _request(db, question)


async def pass_overdue(now: datetime) -> bool:
    """One question whose deadline is over: from PM to Duet and DOT, or one repeat to them. Never to the owner."""
    mark, delivery = aliased(Item), aliased(Item)
    state = mark.body["state"].as_string()
    with_pm = or_(state == pm_engine.WITH_PM, mark.id.is_(None)) if pm_engine.enabled() else state == pm_engine.WITH_PM
    query = (select(Question, mark).join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
             .where(Question.room == office_room(), Question.status == "open",
                    Task.status.not_in(("done", "cancelled")), delivery.id.is_(None), ~pm_engine.owner_turn(mark),
                    or_(and_(with_pm, Question.asked_at <= now - pm_engine.WINDOW),
                        and_(state == pm_engine.WITH_PRIVATE, mark.body[REPEATED].as_string().is_(None),
                             mark.body["until"].as_string() <= now.isoformat(timespec="seconds"))))
             .order_by(Question.qid).limit(1).with_for_update(of=(Task, Question), skip_locked=True))
    async with get_session() as db:
        if not (found := (await db.execute(query)).first()):
            return False
        question, held = found
        if held and held.body["state"] == pm_engine.WITH_PRIVATE:
            held.body = {**held.body, REPEATED: now.isoformat(timespec="seconds")}
            await _request(db, question, repeat=True)
        else:
            await to_curators(db, question)
        return True
