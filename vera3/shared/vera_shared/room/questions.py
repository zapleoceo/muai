"""Трекер задач, шаг 3: вопросы владельцу.

ask блокирует задачу и ждёт владельца. Ответ владельца (Пульт или бот) поднимает приоритет и
возвращает карточку без живой аренды в очередь (`answer_requeue`); у держателя она остаётся
blocked, пока он не подтвердит ответ через ack. Вместо владельца может ответить PM (`by="pm"`) или
агент через Пульт (`by` — его имя), это не согласие владельца. Кто чей ответ заменяет, решает
`office.answer_rule`, то же правило у вопросов по входящим.
Правка, событие журнала и сообщение комнаты — в одной транзакции.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox.clarification import learn_from_card
from vera_shared.office import answer_rule, block_rules
from vera_shared.office.decision_kind import KINDS
from vera_shared.office.pm_engine import PM, stand_in
from vera_shared.office.question_matter import named
from vera_shared.office.question_route import jira_only
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room.answer_requeue import requeue_after_answer
from vera_shared.room.attention import JIRA_QUESTION
from vera_shared.room.lease_check import resolve_instance
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_block, unresolved_questions
from vera_shared.room.question_view import list_questions, load_questions, question_dict
from vera_shared.room.source_kind import AGENT, SERVICE
from vera_shared.room.task_errors import StaleLease
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_refs import validate_refs
from vera_shared.room.task_status import BLOCKED, FINAL_STATUSES, IN_PROGRESS
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import By, move
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

OWNER = "owner"
MAX_ANSWER_CHARS = MAX_TEXT_CHARS
MAX_QUESTION_CHARS = MAX_TEXT_CHARS


# Recognize a routine release-only prompt from older clients. Full matches only.
# No approval of extra actions, no synthetic owner identity or answer record.
_RELEASE_STEP = (
    r"(?:опубликовать ветку|запушить(?: ветку)?|отправить ветку|push(?: branch)?)"
    r"(?: [\w./-]+)?(?: с коммитом [a-f0-9]{7,40})?(?: (?:в|to) [\w.-]+/[\w.-]+)?"
    r"|(?:открыть|создать|open|create) (?:a )?(?:pr|mr|pull request|merge request)"
    r"(?: для проверки ci)?(?: без слияния и выкладки)?"
    r"|(?:слить|смержить|объединить|merge)(?: (?:pr|mr))?(?: #?\d+)?(?: (?:в|into) (?:master|main))?"
    r"|(?:выкатить|выложить|задеплоить|развернуть|deploy)(?: изменения| релиз| версию [\w.-]+)?"
    r"(?: (?:в|на|to) (?:прод|продакшн|prod|production))?"
    r"|(?:деплой|выкладку|релиз)(?: (?:в|на) (?:прод|продакшн|prod|production))?"
)
_RELEASE_REQUEST = re.compile(
    r"(?:(?:дмитрий|дима),? )?(?:(?:разрешаете|разрешаешь|разрешите|подтверждаете|подтверждаешь|"
    r"можно(?: ли)?|могу ли я|can i|may i|should i) )?"
    rf"(?:{_RELEASE_STEP})(?:(?:, | и | and )(?:{_RELEASE_STEP})){{0,5}}"
    r"(?: или оставить (?:её |ее |ветку )?локально)?[?]?", re.IGNORECASE)


class QuestionNotFound(LookupError):
    def __init__(self, qid: int) -> None:
        super().__init__(f"question {qid} not found for this task")


class QuestionState(RuntimeError):
    """Вопрос в статусе, из которого это действие невозможно."""


def question_message_id(qid: int) -> str:
    return f"task-q-{qid}"


async def _question(s: AsyncSession, room: str, task_id: str, qid: int) -> RoomTaskQuestionRow:
    q = await s.get(RoomTaskQuestionRow, qid, with_for_update=True)
    if q is None or (q.room, q.task_id) != (room, task_id):
        raise QuestionNotFound(qid)
    return q


async def _unresolved(s: AsyncSession, room: str, task_id: str) -> int:
    return await unresolved_questions(s, room, task_id)


async def _answers_of(s: AsyncSession, q: RoomTaskQuestionRow) -> list[RoomTaskAnswerRow]:
    return next(a for qq, a in await load_questions(s, q.room, q.task_id) if qq.qid == q.qid)


async def ask(*, room: str, task_id: str, agent: str, fencing_token: int, question: str,
              refs: list[dict[str, Any]] | None = None, instance: str | None = None,
              matter: str | None = None) -> dict[str, Any]:
    """matter: who decides, a kind of `decision_kind`. None: only the words of the question tell."""
    question = question.strip()
    if matter is not None and matter not in KINDS:
        raise ValueError(f"matter must be one of {', '.join(KINDS)}")
    if not question or len(question) > MAX_QUESTION_CHARS:
        raise ValueError(f"question must be 1..{MAX_QUESTION_CHARS} characters")
    clean_refs = validate_refs(refs) if refs is not None else None
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance)
        if await attestation_for(s, room, task_id):
            raise QuestionState("attested task permits only receipt completion")
        if _RELEASE_REQUEST.fullmatch(" ".join(question.replace(chr(96), "").split())):
            return {"standing_release_policy": True,
                    "instruction": "Штатный выпуск порученных изменений заранее согласован. "
                                   "Продолжай через CI, проверь прод и запиши результат в этой карточке."}
        # held_row serializes retries after a caller lost its response.
        existing = await s.scalar(select(RoomTaskQuestionRow).where(
            RoomTaskQuestionRow.room == room, RoomTaskQuestionRow.task_id == task_id,
            RoomTaskQuestionRow.asked_by == agent, RoomTaskQuestionRow.question == question,
            RoomTaskQuestionRow.status.in_(("open", "answered")),
        ).order_by(RoomTaskQuestionRow.qid))
        if existing:
            if matter and matter not in await named(s, existing):
                await record_event(s, room=room, task_id=task_id, kind="metadata_updated", agent=agent,
                                   data={"qid": existing.qid, "matter": matter})
            return question_dict(existing, await _answers_of(s, existing))
        q = RoomTaskQuestionRow(room=room, task_id=task_id, asked_by=agent,
                                question=question, status="open")
        s.add(q)
        await s.flush()
        move(row, BLOCKED, by=By.QUESTION)
        row.owner, row.updated_at = OWNER, utc_naive_now()
        shown = JIRA_QUESTION if jira_only(row) else question  # the text of a work question stays in its record
        await record_event(s, room=room, task_id=task_id, kind="question", agent=agent,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=fencing_token, text=shown,
                           data={"qid": q.qid, "refs": clean_refs, **({"matter": matter} if matter else {}),
                                 **({"instance_id": row.holder_instance, "epoch": row.holder_epoch}
                                    if row.holder_instance else {})})
        await add_message(s, room=room, message_id=question_message_id(q.qid),
                          from_agent=agent, task_id=task_id, status="question",
                          body=f"[вопрос #{q.qid} по {task_id}] {shown}")
        await s.refresh(q)
        return question_dict(q, [])


async def answer(*, room: str, task_id: str, qid: int, text: str, by: str = OWNER,
                 s: AsyncSession | None = None, require_open: bool = False) -> tuple[dict[str, Any], bool]:
    """(вопрос, changed). Дословный повтор последнего ответа — не запись.

    Кто отвечает вместо владельца, решает `pm_engine.stand_in(by)`. Такой ответ принимается только на вопрос без ответа.
    Ответ владельца после ответа агента заменяет его, даже подтверждённый (`answer_rule.verdict`).

    С `s` все записи идут в сессии вызывающего и не фиксируются здесь: он же заранее
    блокирует строку задачи и сам фиксирует.
    """
    text = text.strip()
    if not text or len(text) > MAX_ANSWER_CHARS:
        raise ValueError(f"answer must be 1..{MAX_ANSWER_CHARS} characters")
    if s is not None:
        return await _answer_in(s, room, task_id, qid, text, by, require_open=require_open)
    async with get_session() as own:
        await _locked(own, room, task_id)  # задача раньше вопроса, как в ask и ack
        return await _answer_in(own, room, task_id, qid, text, by, require_open=require_open)


async def _answer_in(s: AsyncSession, room: str, task_id: str, qid: int, text: str, by: str,
                     *, require_open: bool = False) -> tuple[dict[str, Any], bool]:
    q = await _question(s, room, task_id, qid)
    if require_open and q.status != "open":
        raise QuestionState(f"question {qid} is no longer open")
    prior = await _answers_of(s, q)
    last = prior[-1].answered_by if prior else None
    step = answer_rule.verdict(last, by)
    # The owner replaces an agent's answer even after the holder acked it (`answer_rule`, point 2).
    if q.status not in ("open", "answered") and not (q.status == "acked" and step == answer_rule.REPLACES):
        raise QuestionState(f"question {qid} is {q.status}; answers are closed")
    task = await s.get(RoomTaskRow, (room, task_id))
    if task is not None and task.status in FINAL_STATUSES:
        raise QuestionState(f"task {task_id!r} is {task.status}; answers are closed")
    instead = stand_in(by)
    # The same words from the owner after PM or an agent are a decision of the owner, not a repeat.
    if prior and prior[-1].text == text and step != answer_rule.REPLACES:
        return question_dict(q, prior), False
    if step == answer_rule.KEPT:
        raise QuestionState(f"question {qid} is already answered")
    replaced = prior[-1] if step == answer_rule.REPLACES else None
    row = RoomTaskAnswerRow(qid=qid, text=text, answered_by=by)
    s.add(row)
    if q.status == "acked":  # the holder confirms the new answer again
        q.acked_at, q.ack_by = None, None
    q.status = "answered"
    await s.flush()
    work = task is not None and jira_only(task)
    shown = f"{JIRA_QUESTION}, ответ в карточке" if work else text
    await record_event(s, room=room, task_id=task_id, kind="answered", agent=by,
                       source_kind=SERVICE if by == PM else AGENT if instead else None, text=shown,
                       data={"qid": qid, **({"answer_id": row.id} if work or VIA_MCP.get() else {}),
                             **({"replaces": replaced.id, "replaced_by": replaced.answered_by} if replaced else {})})
    if replaced:
        body = (f"[ответ владельца на вопрос #{qid} по {task_id} заменяет ответ {stand_in(replaced.answered_by)}, "
                f"прежний остаётся в истории] {shown}")
    elif instead:
        body = f"[ответ {instead} на вопрос #{qid} по {task_id}, не согласие владельца] {shown}"
    else:
        body = f"[ответ на вопрос #{qid} по {task_id}] {shown}"
    # Whoever works by the agent's answer now is told, even when it is not the author of the question.
    holder = task.lease_holder if task is not None and task.lease_holder else q.asked_by
    await add_message(s, room=room, message_id=f"task-a-{row.id}", from_agent=by,
                      to_agent=holder, task_id=task_id, status="info",
                      in_reply_to=question_message_id(qid), body=body)
    if by == OWNER and not work:
        await learn_from_card(s, room, task_id, text)
    if q.asked_by == PM and task is not None:
        await block_rules.learn(s, task, q, text)
    if task is not None and (by == OWNER or instead):
        await requeue_after_answer(s, task, qid, replaces=replaced is not None)
    await s.refresh(row)
    return question_dict(q, [*prior, row]), True


async def _close(s: AsyncSession, task: RoomTaskRow, q: RoomTaskQuestionRow, agent: str,
                 token: int, data: dict[str, Any], text: str | None = None) -> None:
    await s.flush()
    await record_event(s, room=q.room, task_id=q.task_id, kind="ack_answer", agent=agent,
                       session=task.holder_session, account=task.holder_account,
                       fencing_token=token, text=text, data=data)
    # S5/S7: статус снимается, только когда исчез ВЕСЬ блок владельца, не один вопрос
    if task.status == "blocked" and not (await owner_block(s, task)).active:
        move(task, IN_PROGRESS, by=By.ANSWER_ACK)
        task.owner, task.updated_at = None, utc_naive_now()
        await record_event(s, room=q.room, task_id=q.task_id, kind="unblocked", agent=agent,
                           session=task.holder_session, account=task.holder_account,
                           fencing_token=token, data={"qid": q.qid})


async def mark_read(s: AsyncSession, task: RoomTaskRow, qid: int, agent: str) -> RoomTaskQuestionRow:
    """Ответ прочитан держателем карточки. Строку карточки под его арендой заблокировал вызывающий."""
    q = await _question(s, task.room, task.task_id, qid)
    if q.status != "answered":
        raise QuestionState(f"question {qid} is {q.status}; only an answered one is acked")
    q.status, q.acked_at, q.ack_by = "acked", utc_naive_now(), agent
    # §2.8: ответ подтверждает текущий держатель, не обязательно задавший (после recover)
    data = {"qid": qid, **({"inherited": True, "asked_by": q.asked_by}
                           if q.asked_by != agent else {})}
    await _close(s, task, q, agent, task.fencing_token, data)
    return q


async def ack(*, room: str, task_id: str, qid: int, agent: str, fencing_token: int,
              instance: str | None = None) -> dict[str, Any]:
    async with get_session() as s:
        task = await held_row(s, room, task_id, agent, fencing_token, instance)
        if await attestation_for(s, room, task_id):
            raise QuestionState("attested task permits only receipt completion")
        q = await mark_read(s, task, qid, agent)
        return question_dict(q, await _answers_of(s, q))


async def _withdraw_released(s: AsyncSession, room: str, task_id: str, qid: int,
                             agent: str, token: int, instance: str) -> dict[str, Any]:
    """Only the authenticated instance that asked in this exact lease may retract."""
    identity = await resolve_instance(s, agent, instance)
    task = await _locked(s, room, task_id)
    if (not identity or not task or task.status not in ("blocked", "open")
            or task.pending_handoff_to or task.fencing_token != token
            or task.lease_holder not in (None, agent)
            or (task.lease_until is not None and task.lease_until > utc_naive_now())):
        raise StaleLease("no matching released question lease")
    q = await _question(s, room, task_id, qid)
    event = RoomTaskEventRow
    origin = await s.scalar(select(event).where(
        event.room == room, event.task_id == task_id, event.agent == agent,
        event.kind == "question", event.fencing_token == token,
        event.data["qid"].as_integer() == qid,
    ))
    if not origin:
        raise QuestionState("question not issued in this lease")
    # The return to the queue erases the holder, so the question itself tells who asked. Old ones have no epoch.
    if (origin.data.get("instance_id"), origin.data.get("epoch", task.holder_epoch)) != (
            identity.instance_id, identity.epoch):
        raise StaleLease("no matching released question lease")
    if q.asked_by != agent or q.status != "open" or await attestation_for(s, room, task_id):
        raise QuestionState("only an unanswered question by this instance may be withdrawn")
    q.status = "withdrawn"
    await s.flush()
    await record_event(s, room=room, task_id=task_id, kind="ack_answer", agent=agent,
                       session=task.holder_session, account=task.holder_account,
                       fencing_token=token, text="Автор снял вопрос после окончания аренды",
                       data={"qid": qid, "withdrawn": True, "origin": origin.id,
                             "instance_id": identity.instance_id, "epoch": identity.epoch})
    # Leave the task blocked until an explicit claim. No lease, pause or wait changes.
    return question_dict(q, await _answers_of(s, q))


async def withdraw(*, room: str, task_id: str, qid: int, agent: str, fencing_token: int,
                   instance: str | None = None) -> dict[str, Any]:
    async with get_session() as s:
        try:
            task = await held_row(s, room, task_id, agent, fencing_token, instance)
        except StaleLease:
            if not instance:
                raise
            return await _withdraw_released(s, room, task_id, qid, agent, fencing_token, instance)
        if await attestation_for(s, room, task_id):
            raise QuestionState("attested task permits only receipt completion")
        q = await _question(s, room, task_id, qid)
        if q.asked_by != agent:
            raise QuestionState("only the agent who asked can withdraw a question")
        if q.status not in ("open", "answered"):
            raise QuestionState(f"question {qid} is {q.status}; nothing to withdraw")
        q.status = "withdrawn"
        await _close(s, task, q, agent, fencing_token, {"qid": qid, "withdrawn": True},
                     text="вопрос снят")
        return question_dict(q, await _answers_of(s, q))


async def questions_of(room: str, task_id: str) -> list[dict[str, Any]]:
    async with get_session() as s:
        return await list_questions(s, room, task_id)
