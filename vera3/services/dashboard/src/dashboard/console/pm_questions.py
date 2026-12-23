"""The PM role is the first to see the questions of executors. It closes none of them.

What it cannot settle goes to Duet and DOT, and to the owner if they do not settle it in time. Voice requests,
the work contour and a named decision of the owner go to the owner at once. The executor may get a hint:
a fact that the owner has marked in the rules of the project. It never counts as an answer or consent.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office import pm_engine
from vera_shared.office.intake_common import office_room
from vera_shared.room import questions
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

from dashboard.console import office_pm, pm_role
from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.department import roles
from dashboard.console.pm_brief_role import SOURCE
from dashboard.console.studio_team import state as st

QUESTION = "question"
FAILURES = 3  # repeats of writing a ready answer, under two minutes with the pauses of the engine
_DOWN = "PM недоступен, вопрос передан Дуэту и DOT"
_FINAL = ("done", "cancelled")
Row = dict[str, Any]


def _work(task: Task) -> bool:
    return (area_of(task, load_rules()) != PERSONAL or inbox_project_key(task.project) in {"itstep", "sinos"}
            or any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ()))


def _card(task: Task) -> Row:
    return {k: getattr(task, k) for k in ("project", "task_id", "title", "next_action", "refs")}


def _first(task: Task, question: Question) -> str:
    return pm_role.first_responder(_card(task), question.question, question.asked_by,
                                   work=_work(task), private=is_personal(task), owner_wait=owner_wait(task))


async def _mark(question: Question, state: str, **more: str | bool) -> None:
    await st.put(pm_engine.MARK, str(question.qid),
                 {"state": state, "at": st.clock(), "task_id": question.task_id, **more})


async def _pass_on(db: AsyncSession, question: Question, to: str, *, owner_only: bool = False) -> None:
    """Join the open transaction. The bot takes the question for the owner by the mark.

    owner_only: the model left it to the owner, so an agent cannot close it either.
    """
    if to != pm_role.PRIVATE:
        await _mark(question, pm_role.OWNER, owner_only=owner_only)
        return
    await _mark(question, pm_role.PRIVATE, until=pm_engine.private_until(utc_naive_now()))
    # The question itself is in the card. Its text is not repeated: the matter may be private.
    for principal, name in pm_engine.PRIVATE_RECIPIENTS.items():
        if principal == question.asked_by:
            continue
        await add_message(
            db, room=question.room, task_id=question.task_id, from_agent=pm_engine.PM, to_agent=principal,
            message_id=f"pm-question-{question.qid}-{principal}", status="question",
            in_reply_to=questions.question_message_id(question.qid),
            body=(f"{name}, реши вопрос №{question.qid} карточки {question.task_id}. Рабочее и техническое решай сам: "
                  f"ответь {question.asked_by} в карточке, автор снимет вопрос и продолжит. Нет доступа или ресурса — "
                  "найди исполнителя, у которого они есть. Деньги, выдачу доступов, сообщения другим людям "
                  "и необратимое решает только Дима. Через 10 минут открытый вопрос уйдёт ему."))


async def _hint(db: AsyncSession, question: Question, fact: str) -> None:
    await add_message(
        db, room=question.room, task_id=question.task_id, from_agent=pm_engine.PM, to_agent=question.asked_by,
        message_id=f"pm-fact-{question.qid}", status="info", in_reply_to=questions.question_message_id(question.qid),
        body=(f"Справка из правил проекта к вопросу №{question.qid}: «{fact}» Это сведение, а не решение и не "
              "разрешение. Вопрос открыт, его решат Дуэт и DOT либо Дима."))


async def _open(db: AsyncSession, qid: int) -> tuple[Task, Question] | None:
    """The locked card and its question while PM may still act: open and not claimed for the owner."""
    seen = await db.get(Question, qid)
    task = await _locked(db, seen.room, seen.task_id) if seen else None
    question = await db.get(Question, qid, with_for_update=True, populate_existing=True)
    if (not task or not question or question.status != "open" or task.status in _FINAL
            or await db.get(Item, (pm_engine.DELIVERY, str(qid)))):
        return None
    return task, question


async def _new(qid: int) -> None:
    async with st.atomic(), st._use() as db:
        if await st.find(pm_engine.MARK, str(qid)) or not (found := await _open(db, qid)):
            return
        task, question = found
        to = _first(task, question)
        if to == pm_role.PM and not pm_engine.takes_new():
            to = pm_role.OWNER
        if to != pm_role.PM:
            await _pass_on(db, question, to)
            return
        await _mark(question, pm_role.PM)
        await roles.enqueue(pm_engine.PM, SOURCE, QUESTION, str(qid), {"qid": qid}, rank=task.priority)


async def intake() -> None:
    mark, delivery = aliased(Item), aliased(Item)
    async with st._use() as db:
        fresh = list(await db.scalars(
            select(Question.qid).join(Task, (Task.room == Question.room) & (Task.task_id == Question.task_id))
            .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
            .where(Question.room == office_room(), Question.status == "open", Task.status.not_in(_FINAL),
                   mark.id.is_(None), delivery.id.is_(None)).order_by(Question.qid)))
    for qid in fresh:
        await _new(qid)


async def _pending(qid: int) -> tuple[Task, Question] | None:
    async with st._use() as db:
        mark = await st.find(pm_engine.MARK, str(qid))
        question = await db.get(Question, qid, populate_existing=True)
        if (not mark or mark["state"] != pm_role.PM or not question or question.status != "open"
                or await st.find(pm_engine.DELIVERY, str(qid))):
            return None
        task = await db.get(Task, (question.room, question.task_id), populate_existing=True)
        return (task, question) if task and task.status not in _FINAL else None


def _to(qid: int, to: str, reason: str, *, owner_only: bool = False) -> roles.Fail:
    """PM gives the question away: its event ends as failed with the reason."""
    async def effect() -> None:
        async with st._use() as db:
            if found := await _open(db, qid):
                await _pass_on(db, found[1], to, owner_only=owner_only)

    return roles.Fail(reason, effect)


async def prepare(event: Row) -> roles.Request | roles.Done | roles.Fail:
    qid = event["data"]["payload"]["qid"]
    if not (found := await _pending(qid)):
        return roles.Done("Вопрос уже не ждёт PM")
    if event.get("failures"):
        return _to(qid, pm_role.PRIVATE, f"{_DOWN}: {event['error']}")
    task, question = found
    if (to := _first(task, question)) != pm_role.PM:
        return _to(qid, to, "Вопрос не для PM")
    policy = await office_pm._policy(task.project)
    if not policy.allowed:
        return _to(qid, pm_role.PRIVATE, "Нет правил проекта, вопрос передан Дуэту и DOT")
    if not (facts := pm_role.facts_of(policy.project_rules)):
        return _to(qid, pm_role.PRIVATE, "В правилах проекта нет справок для PM, вопрос передан Дуэту и DOT")
    return pm_role.question_request(_card(task), question.question, policy.prompt, facts, policy.receipt)


async def apply(event: Row, answer: roles.Answer) -> roles.Done | roles.Fail:
    qid = event["data"]["payload"]["qid"]
    if event.get("failures", 0) >= FAILURES:
        return _to(qid, pm_role.PRIVATE, f"{_DOWN}: {event['error']}")
    if not (found := await _pending(qid)):
        return roles.Done("Вопрос уже не ждёт PM")
    policy = await office_pm._policy(found[0].project)
    if not policy.allowed or policy.receipt != (event.get("memo") or {}).get("basis"):
        return _to(qid, pm_role.PRIVATE, "Правила проекта изменились, вопрос передан Дуэту и DOT")
    verdict = pm_role.question_verdict(answer.text, pm_role.facts_of(policy.project_rules))
    if not verdict.text:
        return _to(qid, verdict.to, f"PM передал вопрос дальше: {verdict.basis}",
                   owner_only=verdict.to == pm_role.OWNER)

    async def effect() -> None:
        async with st._use() as db:
            if not (found := await _open(db, qid)):
                return
            task, question = found
            # The card or the rules may have changed while the model was thinking.
            to = _first(task, question)
            fits = to == pm_role.PM and (await office_pm._policy(task.project, db)).receipt == policy.receipt
            await _pass_on(db, question, pm_role.OWNER if to == pm_role.OWNER else pm_role.PRIVATE)
            if fits:
                await _hint(db, question, verdict.text)

    return roles.Done("Вопрос рассмотрен, PM его не закрывает", effect)
