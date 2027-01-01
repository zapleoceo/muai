"""PM reads the reason of a block that nobody works on: a known rule lifts it, a new case is one question.

The model only matches the reason with the rules and words the question. The card, its guards and the return to the
queue are checked in code, again in the transaction that writes the result.
"""
from __future__ import annotations

import logging
from typing import Any, NamedTuple

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import (
    block_rules,
    delivered,
    external_wait,
    pm_acceptance,
    pm_engine,
)
from vera_shared.office.block_rules import Rule
from vera_shared.office.full_brief import whole_step
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_consent import names_owner_matter
from vera_shared.office.pm_recovery import _dependency_block, ready_for_event, stopped
from vera_shared.office.question_route import jira_only
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.questions import question_message_id
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

from dashboard import pm_blockers
from dashboard.console import office_pm, pm_finished, pm_improvements, pm_role
from dashboard.console.department import roles
from dashboard.console.pm_brief_role import SOURCE
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
BLOCK = "block"
FAILURES = 3
STEP = 4000
WAIT_S = 600
GONE = "Карточка уже не ждёт PM"
PM_READS = (pm_acceptance.ACTION, external_wait.FACT)  # PM reads them without the automatic pickup too
UNCLEAR = "факт, которого не хватает для приёмки, он назван в карточке"
Row = dict[str, Any]


class Held(RuntimeError):
    """The block is the same, but something holds the card for a while. The answer is kept and applied later."""


class Found(NamedTuple):
    task: Task
    block: Event
    reason: str
    used: set[str]  # rules that have already returned this card and did not help
    cancelled_improvement: bool
    released: bool = False  # the code is out: PM may wait for an outside fact

    def facts(self) -> list[str] | None:
        """Messages that may prove the awaited fact. None: this block is not about one."""
        return self.block.data["facts"] if external_wait.action(self.block) == external_wait.FACT else None

    def may_improve(self) -> bool:
        return not self.cancelled_improvement and pm_improvements.may_open(self.task)


async def _last_block(db: AsyncSession, task: Task) -> Event | None:
    # A later claim raises the fence and leaves the card blocked: the reason is still the last block.
    return await external_wait.last_block(db, task)


def _reason(task: Task, event: Event) -> str:
    """The block and what was found out after it: an old block alone may ask about something already done."""
    if not task.last_progress_text or not task.last_progress_at or task.last_progress_at <= event.at:
        return event.text
    return f"{event.text}\n\nПозже в ходе работы: {task.last_progress_text}"


async def _find(db: AsyncSession, key: str, block: int, *, lock: bool = False) -> Found | None:
    """The card while its block is the same one and nothing but the reason keeps it from the queue."""
    now = utc_naive_now()
    task = await (_locked(db, office_room(), key) if lock else db.get(Task, (office_room(), key), populate_existing=True))
    if (not task or task.status != "blocked" or task.pending_handoff_to or jira_only(task)
            or task.waiting_decision_owner or task.waiting_until and task.waiting_until > now):
        return None
    event = await _last_block(db, task)
    if not task.auto_pickup and not (event and event.agent == pm_engine.PM and event.source_kind == SERVICE
                                     and (event.data or {}).get("action") in PM_READS):
        return None
    if external_wait.action(event) == external_wait.WAIT:
        return None
    if not event or event.id != block or not (event.text or "").strip() or await _dependency_block(db, task):
        return None
    if await db.scalar(select(Question.qid).where(
            Question.room == task.room, Question.task_id == key, Question.status.in_(("open", "answered"))).limit(1)):
        return None
    label = (await attention_map(db, [task], now))[task.room, key]
    # The watchdog moves the next check forward all the time, PM does not wait for it.
    if not await ready_for_event(db, task, label, now, control=False):
        return None
    used = set(await db.scalars(select(Event.data["rule"].as_string()).where(
        Event.room == task.room, Event.task_id == key, Event.kind == "watchdog_action",
        Event.data["rule"].as_string().is_not(None))))
    cancelled_improvement = (event.agent == pm_engine.PM and event.source_kind == SERVICE
                             and (event.data or {}).get("action") == pm_improvements.CANCELLED_RECHECK)
    return Found(task, event, _reason(task, event), used, cancelled_improvement,
                 bool(await delivered.delivery(db, task)))


async def _same_block(db: AsyncSession, key: str, block: int) -> bool:
    task = await db.get(Task, (office_room(), key), populate_existing=True)
    last = await _last_block(db, task) if task and task.status == "blocked" else None
    return bool(last and last.id == block)


async def _not_now(db: AsyncSession, key: str, block: int) -> roles.Done | roles.Wait:
    """A temporary hold must not end the event: the same block is never taken twice."""
    return roles.Wait("Карточку пока держит другое условие", WAIT_S) if await _same_block(db, key, block) else roles.Done(GONE)


async def _locked_find(db: AsyncSession, key: str, block: int) -> Found | None:
    if (found := await _find(db, key, block, lock=True)) is None and await _same_block(db, key, block):
        raise Held(key)
    return found


async def intake() -> None:
    """Every new block without a holder becomes one event of PM. An old event is not repeated."""
    if not pm_engine.takes_new():
        return
    await _cancelled()
    await _external()
    async with st.atomic(), st._use() as db:
        await pm_improvements.withdraw_unneeded(db)
    now, later = utc_naive_now(), aliased(Event)
    async with st._use() as db:
        rows = list(await db.execute(select(Task.task_id, Event.id, Task.priority).join(Event, (
            Event.room == Task.room) & (Event.task_id == Task.task_id)).where(
            Task.room == office_room(), Task.status == "blocked", or_(
                Task.auto_pickup.is_(True), (Event.agent == pm_engine.PM) & (Event.source_kind == SERVICE)
                & (Event.data["action"].as_string().in_(PM_READS))),
            Task.pending_handoff_to.is_(None), Task.waiting_decision_owner.is_(None),
            or_(Task.lease_holder.is_(None), Task.lease_until <= now),
            stopped(Event), ~exists().where(
                later.room == Task.room, later.task_id == Task.task_id, stopped(later),
                later.id > Event.id)).order_by(Event.id)))
        taken = set(await db.scalars(select(Run.external_id).where(
            Run.source == SOURCE, Run.kind == BLOCK, Run.external_id.in_([f"{row.task_id}:{row.id}" for row in rows]))))
        ready = [row for row in rows if f"{row.task_id}:{row.id}" not in taken and await _find(db, row.task_id, row.id)]
    for row in ready:
        try:
            await roles.enqueue(pm_engine.PM, SOURCE, BLOCK, f"{row.task_id}:{row.id}",
                                {"task_id": row.task_id, "block": row.id}, rank=row.priority)
        except Exception as exc:  # one card must not hold the others
            log.warning("Block of %s was not taken: %s", row.task_id, type(exc).__name__)


async def _external() -> None:
    """Waits for an outside fact: the news goes to PM, a missed date goes to the operator, never to the queue."""
    async with st._use() as db:
        keys = list(await db.scalars(select(Event.task_id).join(Task, (
            Task.room == Event.room) & (Task.task_id == Event.task_id)).where(
            Task.room == office_room(), Task.status == "blocked", Event.kind == "blocked", Event.agent == pm_engine.PM,
            Event.data["action"].as_string() == external_wait.WAIT).distinct()))
    for key in keys:
        try:
            async with st.atomic(), st._use() as db:
                if task := await _locked(db, office_room(), key):
                    await external_wait.check(db, task, utc_naive_now())
        except Exception as exc:  # one card must not hold the others
            log.warning("Outside wait of %s was not checked: %s", key, type(exc).__name__)


async def _cancelled() -> None:
    lack = Task.__table__.alias()
    async with st._use() as db:
        gone = list(await db.scalars(select(lack.c.task_id).where(
            lack.c.room == office_room(), lack.c.status == "cancelled",
            lack.c.task_id.startswith(pm_improvements.PREFIX, autoescape=True))))
        stopped = [] if not gone else [task.task_id for task in await db.scalars(select(Task).where(
            Task.room == office_room(), Task.status == "blocked")) if set(gone) & set(task.depends_on or ())]
    for key in stopped:
        async with st.atomic(), st._use() as db:
            task = await _locked(db, office_room(), key)
            last = await _last_block(db, task) if task else None
            if not last or not (lack := await pm_improvements.cancelled(db, task, last)):
                continue
            linked, task.depends_on = task.depends_on, [dep for dep in task.depends_on if dep != lack.task_id]
            await db.flush()  # the common check must see the card without the cancelled link
            if await _find(db, key, last.id, lock=True):
                await pm_improvements.read_again(db, task, last.id)
            else:
                task.depends_on = linked


def _of(event: Row) -> tuple[str, int]:
    payload = event["data"]["payload"]
    return payload["task_id"], payload["block"]


async def _rules(db: AsyncSession, found: Found, project_rules: str) -> dict[str, Rule]:
    if names_owner_matter(found.reason):
        return {}  # rights, deletion and other steps of the owner: a question every time
    known = {**block_rules.of_rules(project_rules), **await block_rules.of_cases(db, found.task)}
    return {key: rule for key, rule in known.items() if key not in found.used}


async def _asked(db: AsyncSession, project: str | None) -> dict[int, str]:
    """Open questions of PM on the same project: a second card with the same case waits for the same answer."""
    rows = await db.execute(select(Question.qid, Question.question, Task).join(Task, (
        Task.room == Question.room) & (Task.task_id == Question.task_id)).where(
        Question.room == office_room(), Question.status == "open", Question.asked_by == pm_engine.PM,
        Task.project == project).order_by(Question.qid))
    return {qid: text for qid, text, task in rows.all() if not is_personal(task)}


async def on_quota(_event: Row, _message: str) -> roles.Wait:
    return roles.Wait("PM ждёт лимита подписки", WAIT_S)


async def prepare(event: Row) -> roles.Request | roles.Done | roles.Wait:
    key, block = _of(event)
    async with st._use() as db:
        if not (found := await _find(db, key, block)):
            return await _not_now(db, key, block)
        answered = await external_wait.answered(db, found.task) if found.released else []
        if event.get("failures", 0) >= FAILURES:
            if answered:  # the same question again is worse than one more check by the curator
                return _wait(key, block, (found.block.data or {}).get("who") or "dot", UNCLEAR)
            return _question(key, block, "")
        policy = await office_pm._policy(found.task.project, db)
        rules = await _rules(db, found, policy.project_rules)
        step = await whole_step(db, found.task.room, key, found.task.next_action) or ""
        return pm_role.block_request(
            {**{k: getattr(found.task, k) for k in ("project", "task_id", "title")}, "task": redact_view(step)[:STEP]},
            redact_view(found.reason),
            policy.prompt if policy.allowed else "", rules, await _asked(db, found.task.project),
            await pm_improvements.open_ones(db, found.task.project) if found.may_improve() else None,
            correction=event.get("correction"), released={"answered": answered, **(
                {"facts": facts} if (facts := found.facts()) is not None else {})} if found.released else None)


async def apply(event: Row, answer: roles.Answer) -> roles.Done | roles.Again | roles.Wait:
    key, block = _of(event)
    async with st._use() as db:
        if not (found := await _find(db, key, block)):
            return await _not_now(db, key, block)
        verdict = pm_role.block_verdict(answer.text)
        if verdict is None:
            return roles.Again("Ответ не по форме")
        if verdict.kind == "finished":
            if await pm_finished.has_release_remainder(db, found.block):
                return roles.Again("После выпуска остался явный остаток: выбери wait, resume или question")
            if (facts := found.facts()) is not None and verdict.ref not in facts:
                return roles.Again("Для finished нужен ref сообщения из facts, где назван сам факт")
            return _finished(key, block, verdict.text)
        if verdict.kind in ("wait", "resume"):
            if not found.released:
                return roles.Again("wait и resume только для выпущенной карточки")
            if verdict.kind == "resume":
                if await external_wait.resumed(db, found.task, found.block):
                    return roles.Again("Исполнитель уже получал остаток, нового факта нет: выбери wait или question")
                return _resume(key, block, verdict.text)
            if verdict.ref not in pm_engine.PRIVATE_RECIPIENTS:
                return roles.Again("В ref нужен dot или claude-duet")
            return _wait(key, block, verdict.ref, verdict.text)
        if (verdict.kind == "question" and verdict.ref != "new" and found.released
                and await external_wait.answered(db, found.task)):
            return roles.Again("На вопросы карточки уже ответили: выбери wait или resume, для другого решения ref new")
        policy = await office_pm._policy(found.task.project, db)
        rules, open_ = await _rules(db, found, policy.project_rules), await _asked(db, found.task.project)
        improvements = await pm_improvements.open_ones(db, found.task.project) if found.may_improve() else {}
    if verdict.kind == "rule":
        if not (rule := rules.get(verdict.ref)):
            return roles.Again("Такого правила нет в списке")
        return _lift(key, block, verdict.ref, rule)
    if verdict.kind == "same":
        if verdict.ref.isdecimal() and int(verdict.ref) in open_:
            return roles.Wait(f"Такой же вопрос №{verdict.ref} уже задан, PM ждёт ответа", WAIT_S)
        return roles.Again("На такой же вопрос уже ответили", memo={"answered": verdict.ref})
    if verdict.kind == "lack":
        if found.may_improve():
            if verdict.ref and verdict.ref not in improvements:
                return roles.Again("Такой открытой доработки нет в списке")
            return _improve(key, block, verdict.ref, verdict.text)
        if found.cancelled_improvement:
            return _question(key, block, "")
    return _question(key, block, verdict.text)


def _finished(key: str, block: int, result: str) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if found := await _locked_find(db, key, block):
                if ((found.block.data or {}).get("action") == pm_acceptance.ACTION
                        and not await pm_acceptance.current(db, found.task, found.block)):
                    return
                await pm_finished.complete(db, found.task, block, redact_view(result), found.reason)

    return roles.Done("Работа по заданию закончена, карточка закрыта сервером", effect)


def _improve(key: str, block: int, ref: str, lack: str) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if (found := await _locked_find(db, key, block)) and found.may_improve():
                await delivered.only_rest(db, found.task, found.reason)
                await pm_improvements.link(db, found.task, block, ref, lack, found.reason)

    return roles.Done("Нехватка исполнителя стала доработкой", effect)


def _lift(key: str, block: int, ident: str, rule: Rule) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if found := await _locked_find(db, key, block):
                verify = await delivered.only_rest(db, found.task, found.reason)
                await pm_blockers.give_back(
                    db, found.task, utc_naive_now(),
                    f"PM снял блокировку по правилу: {rule.text}. Источник: {rule.source}, версия {rule.version}.",
                    {"from": "blocked", "block": "rule", "rule": ident, "version": rule.version, **verify})

    return roles.Done("Блокировка снята по правилу", effect)


def _resume(key: str, block: int, rest: str) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if found := await _locked_find(db, key, block):
                rest_ = redact_view(rest)
                verify = await delivered.only_rest(db, found.task, f"{rest_}\n{found.reason}")
                await pm_blockers.give_back(db, found.task, utc_naive_now(), f"PM вернул карточку ради остатка: {rest_}",
                                            {"from": "blocked", "block": external_wait.REMAINDER, **verify})

    return roles.Done("Остался шаг исполнителя", effect)


def _wait(key: str, block: int, who: str, condition: str) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if found := await _locked_find(db, key, block):
                await delivered.only_rest(db, found.task, found.reason)
                await external_wait.start(db, found.task, found.block, who, condition, utc_naive_now())

    return roles.Done("Карточка ждёт внешнего факта", effect)


def _question(key: str, block: int, text: str) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            if found := await _locked_find(db, key, block):
                await delivered.only_rest(db, found.task, found.reason)
                await _ask(db, found, redact_view(text) or
                           f"Работа остановлена: {redact_view(found.reason)} Как снять эту блокировку?")

    return roles.Done("Правила нет, PM задал вопрос", effect)


async def _ask(db: AsyncSession, found: Found, text: str) -> None:
    """The usual route of a question: Duet and DOT, then the owner. PM has no lease, so `questions.ask` does not fit."""
    task = found.task
    question = Question(room=task.room, task_id=task.task_id, asked_by=pm_engine.PM, question=text, status="open")
    db.add(question)
    await db.flush()
    await record_event(db, room=task.room, task_id=task.task_id, kind="question", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token, text=text, data={"qid": question.qid})
    await add_message(db, room=task.room, message_id=question_message_id(question.qid), from_agent=pm_engine.PM,
                      task_id=task.task_id, status="question", body=f"[вопрос #{question.qid} по {task.task_id}] {text}")
    block_rules.asked(db, task, question.qid, found.reason)
