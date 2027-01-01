"""Ответ владельца возвращает карточку в очередь под тем же task_id.

Зовётся из `questions.answer` в той же транзакции, под блокировкой строки задачи.
Новых карточек не создаёт; паузу, отсрочку и чужое ожидание владельца не снимает.
Ответ PM или агента возвращает карточку в очередь, но приоритет и ожидание владельца меняет лишь владелец.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import delivered, event_wait, pm_engine, pm_owner_choice
from vera_shared.office.auto_release import HAND_IN, HAND_IN_ENDS
from vera_shared.office.auto_release import NAME as RELEASE_HOLDER
from vera_shared.office.question_route import jira_only
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room import release_queue
from vera_shared.room.owner_block import (
    ANSWER_REQUEUE,
    BY_OWNER,
    PM_REQUEUE,
    answer_was_requeued,
    clear_all_wait,
    owner_wait,
)
from vera_shared.room.personal import is_personal
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice, clear_holder_wait
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.room.wait_link import awaited_answered, awaited_ci
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

ANSWERED_PRIORITY = 1
PAUSE_PRIORITY = 3
ACTOR = "office_dashboard"


async def _open_questions(s: AsyncSession, row: RoomTaskRow) -> int:
    q = RoomTaskQuestionRow
    return await s.scalar(select(func.count()).select_from(q).where(
        q.room == row.room, q.task_id == row.task_id, q.status == "open")) or 0


async def _waited_for_answer(s: AsyncSession, row: RoomTaskRow) -> bool:
    """Ожидание владельца относится к отвеченному вопросу, если его поставил сам спросивший
    после вопроса и в той же аренде. Иначе связь не доказана, и ожидание остаётся."""
    e, q = RoomTaskEventRow, RoomTaskQuestionRow
    wait = await s.scalar(select(e).where(
        e.room == row.room, e.task_id == row.task_id, e.kind == "waiting",
    ).order_by(e.id.desc()).limit(1))
    if wait is None or (wait.data or {}).get("decision_owner") != row.waiting_decision_owner:
        return False
    return bool(await s.scalar(select(e.id).join(
        q, e.data["qid"].as_integer() == q.qid,
    ).where(e.room == row.room, e.task_id == row.task_id, e.kind == "question",
            e.agent == wait.agent, e.fencing_token == wait.fencing_token, e.id < wait.id,
            q.room == row.room, q.task_id == row.task_id, q.status == "answered").limit(1)))


async def _resolve_wait(s: AsyncSession, row: RoomTaskRow, qid: int, now: datetime) -> None:
    if not owner_wait(row) or not await _waited_for_answer(s, row):
        return
    clear_all_wait(row)
    row.updated_at = now
    await record_event(s, room=row.room, task_id=row.task_id, kind="wait_resolved", agent=ACTOR,
                       fencing_token=row.fencing_token, text="Владелец ответил на вопрос карточки",
                       data={"by": BY_OWNER, "qid": qid}, source_kind=SERVICE)


async def _submitted_for_release(s: AsyncSession, row: RoomTaskRow) -> bool:
    """Живой выпуск, очередь ручной сдачи или PR, который ещё не вышел из сдачи."""
    if (row.lease_holder == RELEASE_HOLDER or release_queue.queued(row) or await under_review(s, row)
            or row.waiting_until and await awaited_ci(s, row)):
        return True
    e = RoomTaskEventRow
    submitted = and_(e.kind == "metadata_updated", e.data["action"].as_string() == HAND_IN)
    latest = await s.scalar(select(e.kind).where(
        e.room == row.room, e.task_id == row.task_id,
        or_(submitted, e.kind.in_(HAND_IN_ENDS)),
    ).order_by(e.id.desc()).limit(1))
    return latest == "metadata_updated"


async def _wait_for_event(s: AsyncSession, row: RoomTaskRow, qid: int, text: str, by: str | None,
                          now: datetime) -> bool:
    """Ответ велит ждать события: исполнителю делать нечего, карточка ждёт, а ответ уже исполнен сервером."""
    if (jira_only(row) or is_personal(row) or owner_wait(row) or row.pending_handoff_to or row.waiting_until and row.waiting_until > now
            or not event_wait.says_wait(text, released=(row.next_action or "").startswith(delivered.MARK))
            or await event_wait.unread_answers(s, row, qid)):
        return False
    question = await s.get(RoomTaskQuestionRow, qid)
    question.status, question.acked_at, question.ack_by = "acked", now, ACTOR
    await record_event(s, room=row.room, task_id=row.task_id, kind="ack_answer", agent=ACTOR,
                       fencing_token=row.fencing_token, data={"qid": qid, "event_wait": True}, source_kind=SERVICE)
    row.owner = None
    await event_wait.start(s, row, text, by, now, qid=qid)
    return True


async def requeue_after_answer(s: AsyncSession, row: RoomTaskRow, qid: int, *, replaces: bool = False) -> bool:
    """True, если карточка вернулась в очередь. Ответ «ждать события» её не возвращает. Замена ответа отменяет сдачу по старому решению.

    Кто ответил, берётся из последнего ответа: поздний вызов не примет слова PM или агента за слово владельца.

    Приоритет 3 — пауза: по данным не видно, о ней ли был вопрос, поэтому она остаётся.
    Держатель продолжает работу под своей арендой; у автовыпуска карточка возвращается в очередь."""
    if row.priority >= PAUSE_PRIORITY or _unconfirmed_voice(row.refs):
        return False
    if await attestation_for(s, row.room, row.task_id):
        return False
    stale_submission = replaces and await _submitted_for_release(s, row)
    if not stale_submission and await _open_questions(s, row):
        return False
    now = utc_naive_now()
    answer = RoomTaskAnswerRow
    by, text = (await s.execute(select(answer.answered_by, answer.text).where(
        answer.qid == qid).order_by(answer.id.desc()).limit(1))).one_or_none() or (None, None)
    instead = pm_engine.stand_in(by)
    if instead:
        if owner_wait(row):
            return False
    else:
        if row.priority > ANSWERED_PRIORITY:
            row.priority, row.updated_at = ANSWERED_PRIORITY, now
        await _resolve_wait(s, row, qid, now)
    live = row.lease_holder and row.lease_until and row.lease_until > now
    if live and row.lease_holder != RELEASE_HOLDER:
        if stale_submission:
            await record_event(s, room=row.room, task_id=row.task_id, kind="unblocked", agent=ACTOR,
                               fencing_token=row.fencing_token, text="Новый ответ владельца отменил прежнюю сдачу PR",
                               data={"by": BY_OWNER, "qid": qid, "answer_replaced": True}, source_kind=SERVICE)
        return False
    if not stale_submission and (live or await under_review(s, row)):
        return False
    if not stale_submission and row.status == "open" and await answer_was_requeued(s, row):
        return False  # уже в очереди: второй ответ не пишет второе событие
    if row.waiting_until and (await awaited_answered(s, row) or stale_submission and (
            release_queue.queued(row) or await awaited_ci(s, row)) or await event_wait.current(s, row)):
        clear_holder_wait(row)
    if not stale_submission and await _wait_for_event(s, row, qid, text, by, now):
        return False
    prior = return_to_queue(row, by=By.ANSWER, now=now)
    row.owner = None
    # при самоподборе карточки никто не раздаёт: без автоподбора после ответа PM её не возьмут
    if not instead or is_self_pickup(row.project):
        row.auto_pickup = row.auto_pickup or not await pm_owner_choice.owner_assigned(s, row)
    await record_event(s, room=row.room, task_id=row.task_id, kind="unblocked", agent=ACTOR,
                       fencing_token=row.fencing_token,
                       text=("Новый ответ владельца отменил прежнюю сдачу PR, карточка снова в очереди"
                             if stale_submission else f"{instead or 'Владелец'} ответил, карточка снова в очереди"),
                       data={"requeue": PM_REQUEUE if instead else ANSWER_REQUEUE, "qid": qid, "was": prior,
                             **({"answer_replaced": True} if stale_submission else {})},
                       source_kind=SERVICE)
    return True


def left_with_answer(now: datetime) -> ColumnElement[bool]:
    """Условие SQL для сторожа: на вопрос ответили, а живой аренды нет, подтвердить ответ некому."""
    q, t = RoomTaskQuestionRow, RoomTaskRow
    return and_(t.status.in_(HELD_STATUSES), or_(t.lease_until.is_(None), t.lease_until <= now),
                exists().where(q.room == t.room, q.task_id == t.task_id, q.status == "answered"))


async def requeue_answered(s: AsyncSession, row: RoomTaskRow) -> bool:
    """Аренда кончилась уже после ответа владельца: карточка уходит в очередь вместе с ответом."""
    q = RoomTaskQuestionRow
    qid = await s.scalar(select(func.max(q.qid)).where(
        q.room == row.room, q.task_id == row.task_id, q.status == "answered"))
    return qid is not None and await requeue_after_answer(s, row, qid)
