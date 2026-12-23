"""A question gets its next holder. Shared by the dashboard, where PM works, and the bot, which works without it.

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
from vera_shared.office.question_route import first_responder, in_jira, jira_only
from vera_shared.room.messages import add_message
from vera_shared.room.questions import question_message_id
from vera_shared.timeutil import utc_naive_now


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


async def pass_on(db: AsyncSession, question: Question, to: str, *, owner_only: bool = False) -> None:
    """Join the transaction that holds the lock of the question. Does nothing if somebody after PM has it already
    or if the card belongs to the work contour.

    to: what `first_responder` said. All that is not for the owner at once is for Duet and DOT.

    owner_only: the model left it to the owner. An agent cannot answer it in his place, but the need is not proven.
    """
    task = await db.get(Task, (question.room, question.task_id))
    if task is None or jira_only(task, question.asked_by):
        return
    mark = await db.get(Item, (pm_engine.MARK, str(question.qid)), populate_existing=True)
    if mark and mark.body["state"] != pm_engine.WITH_PM:
        return
    to = to if to == pm_engine.WITH_OWNER else pm_engine.WITH_PRIVATE
    if not mark:
        mark = Item(kind=pm_engine.MARK, id=str(question.qid))
        db.add(mark)
    mark.body = {"id": str(question.qid), "state": to, "task_id": question.task_id,
                 "at": datetime.now(UTC).isoformat(timespec="seconds"), "owner_only": owner_only}
    if to == pm_engine.WITH_PRIVATE:
        mark.body = {**mark.body, "until": pm_engine.private_until(utc_naive_now())}
        await _request(db, question)


async def route_next(now: datetime) -> bool:
    """One question that PM does not handle, or one repeat to Duet and DOT.

    With PM switched off a new question is routed at once, otherwise PM has its time first. The owner gets it only by
    the rule of `first_responder`, never because the time is over.
    """
    mark, delivery = aliased(Item), aliased(Item)
    state = mark.body["state"].as_string()
    late = Question.asked_at <= now - pm_engine.WINDOW
    left = and_(or_(mark.id.is_(None), state == pm_engine.WITH_PM), late)
    if not pm_engine.enabled():
        left = or_(left, mark.id.is_(None))
    query = (select(Question, Task, mark).join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
             .where(Question.room == office_room(), Question.status == "open",
                    Task.status.not_in(("done", "cancelled")), delivery.id.is_(None), ~pm_engine.owner_turn(mark),
                    or_(left, and_(state == pm_engine.WITH_PRIVATE, mark.body[pm_engine.REPEATED].as_string().is_(None),
                                   mark.body["until"].as_string() <= now.isoformat(timespec="seconds"))))
             .order_by(Question.qid).limit(1).with_for_update(of=(Task, Question), skip_locked=True))
    async with get_session() as db:
        query = query.where(Question.qid.not_in(await in_jira(db)))
        if not (found := (await db.execute(query)).first()):
            return False
        question, task, held = found
        if held and held.body["state"] == pm_engine.WITH_PRIVATE:
            held.body = {**held.body, pm_engine.REPEATED: now.isoformat(timespec="seconds")}
            await _request(db, question, repeat=True)
        else:
            await pass_on(db, question, first_responder(task, question))
        return True
