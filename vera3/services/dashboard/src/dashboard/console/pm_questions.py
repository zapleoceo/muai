"""The PM role is the first to see the questions of executors. It closes none of them.

What it cannot settle goes to Duet and DOT, and on to the owner only when one of them confirms the need. Voice
requests, the work contour and a plain request for the owner's approval go to the owner at once. The executor may
get a hint: a fact that the owner has marked in the rules of the project. It never counts as an answer or consent.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.office.intake_common import office_room
from vera_shared.office.question_handoff import pass_on
from vera_shared.office.question_route import first_responder, in_jira
from vera_shared.room import questions
from vera_shared.room.messages import add_message
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.task_store import _locked

from dashboard.console import office_pm, pm_role
from dashboard.console.department import roles
from dashboard.console.pm_brief_role import SOURCE
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
QUESTION = "question"
FAILURES = 3  # repeats of writing a ready answer, under two minutes with the pauses of the engine
_DOWN = "PM недоступен, вопрос передан Дуэту и DOT"
_FINAL = FINAL_STATUSES
Row = dict[str, Any]


def _card(task: Task) -> Row:
    return {k: getattr(task, k) for k in ("project", "task_id", "title", "next_action", "refs")}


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


async def _with_pm(qid: int) -> bool:
    mark = await st.find(pm_engine.MARK, str(qid))
    return bool(mark and mark["state"] == pm_engine.WITH_PM)


async def _new(qid: int) -> None:
    async with st.atomic(), st._use() as db:
        # The mark is read under the lock: the bot may have just given the question to Duet and DOT.
        if not (found := await _open(db, qid)) or await st.find(pm_engine.MARK, str(qid)):
            return
        task, question = found
        to = await first_responder(db, task, question)
        if to != pm_engine.WITH_PM or not pm_engine.takes_new():
            await pass_on(db, question, to)
            return
        await st.put(pm_engine.MARK, str(qid), {"state": pm_engine.WITH_PM, "at": st.clock(), "task_id": question.task_id})
        await roles.enqueue(pm_engine.PM, SOURCE, QUESTION, str(qid), {"qid": qid}, rank=task.priority)


async def intake() -> None:
    mark, delivery = aliased(Item), aliased(Item)
    async with st._use() as db:
        fresh = list(await db.scalars(
            select(Question.qid).join(Task, (Task.room == Question.room) & (Task.task_id == Question.task_id))
            .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
            .where(Question.room == office_room(), Question.status == "open", Task.status.not_in(_FINAL),
                   mark.id.is_(None), delivery.id.is_(None),
                   Question.qid.not_in(await in_jira(db))).order_by(Question.qid)))
    for qid in fresh:
        try:
            await _new(qid)
        except Exception as exc:  # one question must not hold the others
            log.warning("Question #%s was not taken: %s", qid, type(exc).__name__)


async def _pending(qid: int) -> tuple[Task, Question] | None:
    async with st._use() as db:
        question = await db.get(Question, qid, populate_existing=True)
        if (not await _with_pm(qid) or not question or question.status != "open"
                or await st.find(pm_engine.DELIVERY, str(qid))):
            return None
        task = await db.get(Task, (question.room, question.task_id), populate_existing=True)
        return (task, question) if task and task.status not in _FINAL else None


def _to(qid: int, to: str, reason: str, *, owner_only: bool = False) -> roles.Fail:
    """PM gives the question away: its event ends as failed with the reason."""
    async def effect() -> None:
        async with st._use() as db:
            if found := await _open(db, qid):
                await pass_on(db, found[1], to, owner_only=owner_only)

    return roles.Fail(reason, effect)


async def on_quota(event: Row, _message: str) -> roles.Done | roles.Fail:
    """The executor does not wait for the reset: Duet and DOT get the question now."""
    qid = event["data"]["payload"]["qid"]
    if not await _pending(qid):
        return roles.Done("Вопрос уже не ждёт PM")
    return _to(qid, pm_engine.WITH_PRIVATE, f"{_DOWN}: лимит подписки исчерпан (quota_exhausted)")


async def prepare(event: Row) -> roles.Request | roles.Done | roles.Fail:
    qid = event["data"]["payload"]["qid"]
    if not (found := await _pending(qid)):
        return roles.Done("Вопрос уже не ждёт PM")
    task, question = found
    async with st._use() as db:
        to = await first_responder(db, task, question)
    if to != pm_engine.WITH_PM:
        return _to(qid, to, "Вопрос не для PM")
    if event.get("failures"):
        return _to(qid, pm_engine.WITH_PRIVATE, f"{_DOWN}: {event['error']}")
    policy = await office_pm._policy(task.project)
    if not policy.allowed:
        return _to(qid, pm_engine.WITH_PRIVATE, "Нет правил проекта, вопрос передан Дуэту и DOT")
    if not (facts := pm_role.facts_of(policy.project_rules)):
        return _to(qid, pm_engine.WITH_PRIVATE, "В правилах проекта нет справок для PM, вопрос передан Дуэту и DOT")
    return pm_role.question_request(_card(task), question.question, policy.prompt, facts, policy.receipt)


async def apply(event: Row, answer: roles.Answer) -> roles.Done | roles.Fail:
    qid = event["data"]["payload"]["qid"]
    if event.get("failures", 0) >= FAILURES:
        return _to(qid, pm_engine.WITH_PRIVATE, f"{_DOWN}: {event['error']}")
    if not (found := await _pending(qid)):
        return roles.Done("Вопрос уже не ждёт PM")
    policy = await office_pm._policy(found[0].project)
    if not policy.allowed or policy.receipt != (event.get("memo") or {}).get("basis"):
        return _to(qid, pm_engine.WITH_PRIVATE, "Правила проекта изменились, вопрос передан Дуэту и DOT")
    verdict = pm_role.question_verdict(answer.text, pm_role.facts_of(policy.project_rules))
    if not verdict.text:
        return _to(qid, pm_engine.WITH_PRIVATE, f"PM передал вопрос дальше: {verdict.basis}", owner_only=verdict.owner_only)

    async def effect() -> None:
        async with st._use() as db:
            if not (found := await _open(db, qid)) or not await _with_pm(qid):
                return
            task, question = found
            # The card or the rules may have changed while the model was thinking.
            to = await first_responder(db, task, question)
            fits = to == pm_engine.WITH_PM and (await office_pm._policy(task.project, db)).receipt == policy.receipt
            await pass_on(db, question, to, offer_dispatcher=not fits)
            if fits:
                await _hint(db, question, verdict.text)

    return roles.Done("Вопрос рассмотрен, PM его не закрывает", effect)
