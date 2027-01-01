"""A question gets its next holder. Shared by the dashboard, where PM works, and the bot, which works without it.

Every step runs under the lock of the question, so the mark and the messages are written once by one of them.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.util import AliasedClass

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import live_dispatcher_keys
from vera_shared.office import machine_leads, pm_engine
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.office.question_route import first_responder, in_jira, jira_only
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import OWNER_PAUSE, pause_slots, pause_state
from vera_shared.room.personal import is_personal, plain_agent
from vera_shared.room.privacy import personal_card
from vera_shared.room.questions import question_message_id
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
_RUNTIME = "dispatcher_question_runtime"
_VERSION = 1
_POLL_S = 5
_FRESH = timedelta(seconds=20)
_DISPATCH_WINDOW = timedelta(seconds=30)
_SKIP_ASKERS = {pm_engine.PM, *(name.casefold() for name in DISPATCHERS)}
_MINUTES = int(pm_engine.PRIVATE_WINDOW.total_seconds() // 60)  # of one window, for the words of a request
_LIMIT = int(pm_engine.ANSWER_LIMIT.total_seconds() // 60)
_LAPTOPS = (machine_leads.ACER, machine_leads.ASUS)


async def _request(db: AsyncSession, question: Question, *, repeat: bool = False) -> None:
    """The question itself is in the card. Its text is not repeated: the matter may be private."""
    author = await db.scalar(select(pm_engine.asking_session()).where(Question.qid == question.qid))
    await _request_leads(db, question, author, repeat=repeat)
    for principal, name in pm_engine.PRIVATE_RECIPIENTS.items():
        if pm_engine.asks_himself(principal, question.asked_by, author):
            continue
        ident = pm_engine.request_id(question.qid, principal, repeat=repeat)
        if await db.scalar(select(Message.id).where(Message.room == question.room, Message.message_id == ident)):
            log.warning("Question #%s: message %s is already there, not sent again", question.qid, ident)
            continue  # somebody may have taken the name; the other curator is still asked
        await add_message(
            db, room=question.room, task_id=question.task_id, from_agent=pm_engine.PM, to_agent=principal,
            message_id=ident, status="question",
            in_reply_to=question_message_id(question.qid),
            body=(f"{name}, {'вопрос ещё открыт, ' if repeat else ''}реши вопрос №{question.qid} карточки "
                  f"{question.task_id}. Рабочее и техническое решай сам и закрой вопрос: ответь "
                  f"на это сообщение со status={pm_engine.CLOSES} и своим instance, текст станет ответом исполнителю. "
                  "Сообщение с другим статусом вопрос не закрывает. Нет доступа или ресурса — найди исполнителя, у которого они есть. "
                  "Деньги, выдачу прав, сообщения другим людям и необратимое решает только Дима. Если без его решения "
                  f"продолжить нельзя, ответь на это сообщение со status={pm_engine.CONFIRMS}, своим instance и напиши причину: вопрос "
                  "уйдёт ему вместе с ней. Если вы оба молчите, вопрос обычной карточки сам уйдёт Диме в Telegram "
                  f"через {2 * _MINUTES} минут после первой просьбы. Любой твой ответ на это сообщение, например "
                  f"«разбираюсь», откладывает это на {_MINUTES} минут, но не дольше {_LIMIT} минут от вопроса. "
                  f"Совет Диме без решения пришли со status={pm_engine.ADVISES}: он увидит его вместе с вопросом."))


async def _request_leads(db: AsyncSession, question: Question, author: str | None, *, repeat: bool) -> None:
    """The live lead of each laptop is asked along with Duet and DOT. He has the rights of any agent: he may close
    a working question and advise, but a personal card and the matters of the owner stay out of his reach."""
    task = await db.get(Task, (question.room, question.task_id))
    if task is None or is_personal(task):
        return
    found = await machine_leads.leads(db, utc_naive_now())
    for lead in (found[computer] for computer in _LAPTOPS if computer in found):
        ident = pm_engine.lead_request_id(question.qid, lead.computer, repeat=repeat)
        if (author and lead.session.casefold() == author.casefold()) or await db.scalar(
                select(Message.id).where(Message.room == question.room, Message.message_id == ident)):
            continue
        await add_message(
            db, room=question.room, task_id=question.task_id, from_agent=pm_engine.PM, to_agent=lead.session,
            message_id=ident, status="question", in_reply_to=question_message_id(question.qid),
            body=(f"{lead.session}, ты дежурный {machine_leads.TITLES[lead.computer]}. "
                  f"{'Вопрос ещё открыт. ' if repeat else ''}Помоги с вопросом №{question.qid} карточки "
                  f"{question.task_id}. Если он рабочий и ты знаешь ответ, ответь на это сообщение со "
                  f"status={pm_engine.CLOSES} и своим instance, текст станет ответом исполнителю. Деньги, выдачу прав, "
                  "сообщения другим людям и необратимое решает только Дима: по ним пришли совет со "
                  f"status={pm_engine.ADVISES}, он увидит его вместе с вопросом. DOT и Дуэт спрошены одновременно с тобой."))


async def pass_on(db: AsyncSession, question: Question, to: str, *, owner_only: bool = False,
                  offer_dispatcher: bool = True) -> None:
    """Join the transaction that holds the lock of the question. Does nothing if somebody after PM has it already
    or if the card belongs to the work contour.

    to: what `first_responder` said. All that is not for the owner at once is for Duet and DOT.

    owner_only: the model left it to the owner. An agent cannot answer it in his place, but the need is not proven.
    offer_dispatcher: false after a valid PM hint, when the next step is the existing curator route.
    """
    task = await db.get(Task, (question.room, question.task_id))
    if task is None or jira_only(task):
        return
    mark = await db.get(Item, (pm_engine.MARK, str(question.qid)), populate_existing=True)
    if mark and mark.body["state"] != pm_engine.WITH_PM:
        return
    now = utc_naive_now()
    if (offer_dispatcher and mark and mark.body.get("task_id", question.task_id) == question.task_id
            and to != pm_engine.WITH_OWNER and not owner_only and await _dispatcher_ready(db, now)
            and await _dispatcher_eligible(db, task, question)
            and await first_responder(db, task, question) == pm_engine.WITH_PM
            and await db.scalar(_open_questions(aliased(Item), aliased(Item))
                                .where(Question.qid == question.qid).with_only_columns(Question.qid))):
        mark.body = {"id": str(question.qid), "state": pm_engine.WITH_DISPATCHER, "task_id": task.task_id,
                     "room": task.room, "qid": question.qid, "version": _VERSION, "at": now.isoformat(),
                     "until": (now + _DISPATCH_WINDOW).isoformat(timespec="seconds")}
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


def _open_questions(mark: AliasedClass[Item], delivery: AliasedClass[Item]) -> Select[tuple[Question, Task, Item]]:
    return (select(Question, Task, mark).join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
            .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
            .where(Question.room == office_room(), Question.status == "open", Task.status.not_in(FINAL_STATUSES),
                   delivery.id.is_(None), ~pm_engine.owner_turn(mark)))


async def _lock_candidate(db: AsyncSession, query: Select[tuple[Question, Task, Item]]) -> int | None:
    return await db.scalar(query.with_only_columns(Question.qid).order_by(Question.qid).limit(1)
                           .with_for_update(of=(Task, Question), skip_locked=True))


async def _current_candidate(db: AsyncSession, query: Select[tuple[Question, Task, Item]],
                             qid: int) -> Row[tuple[Question, Task, Item]] | None:
    # PostgreSQL can lock the card after a competing transaction committed a new mark. Read again under that lock.
    found = (await db.execute(query.where(Question.qid == qid).execution_options(populate_existing=True))).first()
    return found if found and not jira_only(found[1]) else None


async def _dispatcher_eligible(db: AsyncSession, task: Task, question: Question) -> bool:
    return (task.project == "muai" and not is_personal(task) and not jira_only(task)
            and plain_agent(question.asked_by).casefold() not in _SKIP_ASKERS
            and not any((await pause_state(db, task.room, task.task_id)).values()))


async def _dispatcher_control(db: AsyncSession, *, lock: bool = False) -> dict:
    item = await db.get(Item, (live_dispatcher_keys.CONTROL_KIND, live_dispatcher_keys.KEY),
                        populate_existing=True, with_for_update=lock)
    return item.body if item else {}


async def _dispatcher_ready(db: AsyncSession, now: datetime) -> bool:
    control = await _dispatcher_control(db)
    runtime = await db.get(Item, (_RUNTIME, live_dispatcher_keys.KEY), populate_existing=True)
    if not runtime or type(runtime.body.get("version")) is not int or runtime.body["version"] != _VERSION:
        return False
    if control.get("mode") == "paused":
        return False
    try:
        checked = datetime.fromisoformat(runtime.body["checked_at"])
        return (timedelta() <= now - checked <= _FRESH
                and (not control.get("changed_at") or checked >= datetime.fromisoformat(control["changed_at"])))
    except (KeyError, TypeError, ValueError):
        return False


def _not_paused_by_owner() -> ColumnElement[bool]:
    pause = (select(Event.kind).where(Event.room == Task.room, Event.task_id == Task.task_id, pause_slots()[OWNER_PAUSE])
             .order_by(Event.id.desc()).limit(1).correlate(Task).scalar_subquery())
    return func.coalesce(pause, "") != "paused"


def silence_counts(now: datetime, *, overdue: ColumnElement[bool] | None = None) -> ColumnElement[bool]:
    """Silence of Duet and DOT may bring the question to the owner. The card may change after the handover, so the bot
    asks the same before each automatic message.

    overdue: when it is true, a reply like "looking into it" holds the question no more."""
    idle = ~pm_engine.taken_up(now)
    return and_(~personal_card(Task), _not_paused_by_owner(), idle if overdue is None else or_(idle, overdue))


def _dispatcher_mark(mark: AliasedClass[Item]) -> ColumnElement[bool]:
    body = mark.body
    return and_(body["state"].as_string() == pm_engine.WITH_DISPATCHER, body["version"].as_integer() == _VERSION,
                body["room"].as_string() == Question.room, body["task_id"].as_string() == Question.task_id,
                body["qid"].as_integer() == Question.qid, _not_paused_by_owner())


def _dispatcher_scope() -> ColumnElement[bool]:
    return and_(Task.project.is_not_distinct_from("muai"), Task.personal.is_not(True))


async def _dispatcher_pass(db: AsyncSession, task: Task, question: Question, mark: Item,
                           now: datetime, *, acknowledged: bool) -> None:
    to = await first_responder(db, task, question)
    if to == pm_engine.WITH_JIRA:
        return
    if to == pm_engine.WITH_OWNER:
        mark.body = {"id": str(question.qid), "state": to, "task_id": task.task_id,
                     "at": now.isoformat(), "owner_only": False}
        return
    acknowledged = acknowledged and to == pm_engine.WITH_PM
    mark.body = {**mark.body, "state": pm_engine.WITH_PRIVATE, "at": now.isoformat(),
                 "until": pm_engine.private_until(now),
                 "dispatcher_pass": "no_confirmed_answer" if acknowledged else "unavailable_or_expired"}
    if acknowledged:
        mark.body = {**mark.body, "dispatcher_ack_at": now.isoformat()}
    await _request(db, question)


async def poll_dispatcher(now: datetime) -> None:
    """One successful poll by the live service proves readiness, even when no questions are waiting."""
    mark = aliased(Item)
    async with get_session() as db:
        if (await _dispatcher_control(db, lock=True)).get("mode") == "paused":
            return
        query = _open_questions(mark, aliased(Item)).where(_dispatcher_mark(mark), _dispatcher_scope())
        qid = await _lock_candidate(db, query.where(Question.qid.not_in(await in_jira(db))))
        if qid is not None and (found := await _current_candidate(db, query, qid)):
            question, task, held = found
            valid = held.body["until"] > now.isoformat(timespec="seconds")
            await _dispatcher_pass(db, task, question, held, now,
                                   acknowledged=valid and await _dispatcher_eligible(db, task, question))
        runtime = await db.get(Item, (_RUNTIME, live_dispatcher_keys.KEY), with_for_update=True)
        if not runtime:
            runtime = Item(kind=_RUNTIME, id=live_dispatcher_keys.KEY)
            db.add(runtime)
        runtime.body = {"version": _VERSION, "checked_at": now.isoformat()}


async def run_dispatcher_questions(allowed: asyncio.Event) -> None:
    while True:
        await allowed.wait()
        try:
            await poll_dispatcher(utc_naive_now())
        except Exception as exc:
            log.warning("Dispatcher question poll failed: %s", type(exc).__name__)
        await asyncio.sleep(_POLL_S)


async def route_next(now: datetime, failed: set[int]) -> bool:
    """One question that PM does not handle, one repeat to Duet and DOT, or one question that they left open.

    With PM switched off a new question is routed at once, otherwise PM has its time first. The owner gets it by the
    rule of `first_responder`, or when the time after the repeat is over: both laptops may be off, and an open question
    locks the card. A question of a personal card stays with Duet and DOT, one of a card paused by the owner waits.
    A reply of somebody who was asked gives one more window, up to `ANSWER_LIMIT` from the question.

    failed: questions that raised an error in this pass. They are left out, the others go on.
    """
    mark, delivery = aliased(Item), aliased(Item)
    state = mark.body["state"].as_string()
    late = Question.asked_at <= now - pm_engine.WINDOW
    left = and_(or_(mark.id.is_(None), state == pm_engine.WITH_PM), late)
    if not pm_engine.enabled():
        left = or_(left, mark.id.is_(None))
    async with get_session() as db:
        due = mark.body["until"].as_string() <= now.isoformat(timespec="seconds")
        fallback = or_(due, ~_dispatcher_scope()) if await _dispatcher_ready(db, now) else True
        offered = and_(_dispatcher_mark(mark), fallback)
        repeated_at = mark.body[pm_engine.REPEATED].as_string()
        # Counted from the repeat itself: `until` is the deadline of the first request.
        unanswered = and_(repeated_at <= (now - pm_engine.PRIVATE_WINDOW).isoformat(timespec="seconds"),
                          silence_counts(now, overdue=pm_engine.overdue(now)))
        silent = and_(state == pm_engine.WITH_PRIVATE, or_(and_(repeated_at.is_(None), due), unanswered))
        query = _open_questions(mark, delivery).where(or_(left, offered, silent))
        if (qid := await _lock_candidate(db, query.where(Question.qid.not_in([*await in_jira(db), *failed])))) is None:
            return False
        if not (found := await _current_candidate(db, query, qid)):
            failed.add(qid)
            return True
        question, task, held = found
        try:
            async with db.begin_nested():
                if held and held.body["state"] == pm_engine.WITH_PRIVATE and held.body.get(pm_engine.REPEATED):
                    if is_personal(task):  # lower() of a database may miss a Cyrillic name in capitals
                        failed.add(qid)
                        return True
                    held.body = {**held.body, "state": pm_engine.WITH_OWNER, pm_engine.AUTOMATIC: True,
                                 "at": now.isoformat(timespec="seconds")}
                elif held and held.body["state"] == pm_engine.WITH_PRIVATE:
                    held.body = {**held.body, pm_engine.REPEATED: now.isoformat(timespec="seconds")}
                    await _request(db, question, repeat=True)
                elif held and held.body["state"] == pm_engine.WITH_DISPATCHER:
                    await _dispatcher_pass(db, task, question, held, now, acknowledged=False)
                else:
                    await pass_on(db, question, await first_responder(db, task, question))
        except Exception as exc:
            log.warning("Question #%s was not handed over: %s", qid, type(exc).__name__)
            failed.add(qid)
        return True
