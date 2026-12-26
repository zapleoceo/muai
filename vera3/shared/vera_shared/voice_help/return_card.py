"""Просьба, по которой владелец ответил, а за сутки никто не взялся: карточка возвращается агентам."""
from __future__ import annotations

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine, pm_owner_choice
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import BY_OWNER, owner_wait, pause_state
from vera_shared.room.questions import OWNER
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.queue_filters import _not_waiting, _unresolved_question
from vera_shared.room.review_guard import review_condition, under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_status import IN_PROGRESS, OPEN
from vera_shared.room.tasks import _locked
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for
from vera_shared.voice_help.policy import AGENT, ESCALATE_TO
from vera_shared.voice_help.tracking import FINAL_TASK_STATUSES

PAUSE_PRIORITY = 3


async def waits_for_owner(room: str, task_id: str) -> bool:
    """Дело за владельцем: вопрос по карточке открыт и обращён к нему либо карточка ждёт его решения."""
    q, mark = RoomTaskQuestionRow, aliased(ConsoleStudioItemRow)
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (room, task_id))
        return task is not None and owner_wait(task) or bool(await s.scalar(
            select(q.qid).outerjoin(mark, pm_engine.mark_of(mark)).where(
                q.room == room, q.task_id == task_id, q.status == "open", pm_engine.owner_turn(mark)).limit(1)))


async def waits_for_executor(room: str, task_id: str) -> bool:
    """Карточка снова ждёт исполнителя: в очереди или в работе с истёкшей арендой, и при этом не сдана на проверку,
    не ждёт срока или CI, ответа владельца и того, кому её предложили. Признаки те же, что у подбора `next`.

    Сданная работа (`blocked`, проверка, ожидание выпуска) тоже без держателя, но пропажей не считается."""
    t, now = RoomTaskRow, utc_naive_now()
    lapsed = or_(t.lease_holder.is_(None), t.lease_holder == AGENT, t.lease_until.is_(None), t.lease_until <= now)
    async with get_session() as s:
        return bool(await s.scalar(select(t.task_id).where(
            t.room == room, t.task_id == task_id,
            or_(t.status == OPEN, and_(t.status == IN_PROGRESS, lapsed)),
            t.pending_handoff_to.is_(None), _not_waiting(now), ~_unresolved_question(), ~review_condition())))


async def last_owner_answer(room: str, task_id: str) -> int:
    """Номер последнего ответа владельца по карточке, 0 — ответов не было."""
    q, a = RoomTaskQuestionRow, RoomTaskAnswerRow
    async with get_session() as s:
        return await s.scalar(select(a.id).join(q, q.qid == a.qid).where(
            q.room == room, q.task_id == task_id, a.answered_by == OWNER).order_by(a.id.desc()).limit(1)) or 0


async def return_to_agents(room: str, task_id: str, answer: int) -> bool:
    """Снова в очередь, координатору сообщение. Один раз на ответ: повтор после сбоя ничего не меняет.

    False — возвращать нельзя: в работе, на паузе, ждёт другую карточку, источник не подтверждён."""
    now, q, message_id = utc_naive_now(), RoomTaskQuestionRow, f"{task_id}-returned-{answer}"
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if await s.scalar(select(RoomMessageRow.id).where(
                RoomMessageRow.room == room, RoomMessageRow.message_id == message_id)):
            return True
        if (row is None or row.status in FINAL_TASK_STATUSES or row.priority >= PAUSE_PRIORITY or row.recovery_hold
                or row.lease_until and row.lease_until > now or row.waiting_until and row.waiting_until > now
                or _unconfirmed_voice(row.refs) or (await pause_state(s, room, task_id))[BY_OWNER]
                or await attestation_for(s, room, task_id) or await under_review(s, row) or not await _deps_done(s, row)
                or await s.scalar(select(exists().where(
                    q.room == room, q.task_id == task_id, q.status == "open")))):
            return False
        prior = return_to_queue(row, by=By.ANSWER, now=now)
        row.owner = None
        row.auto_pickup = row.auto_pickup or not await pm_owner_choice.owner_assigned(s, row)
        await record_event(
            s, room=room, task_id=task_id, kind="unblocked", agent=AGENT, source_kind=SERVICE,
            fencing_token=row.fencing_token, text="После ответа владельца за сутки никто не взялся, карточка снова в очереди",
            data={"action": "returned_after_answer", "was": prior})
        await add_message(
            s, room=room, message_id=message_id, from_agent=AGENT, to_agent=ESCALATE_TO,
            task_id=task_id, status="request",
            body=f"Владелец ответил по просьбе, но сутки её никто не берёт. Назначь исполнителя: {task_id}")
        return True
