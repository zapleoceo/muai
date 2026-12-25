"""Просьба, по которой владелец ответил, а за сутки никто не взялся: карточка возвращается агентам."""
from __future__ import annotations

from sqlalchemy import exists, select
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine, pm_models
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import BY_OWNER, owner_wait, pause_state
from vera_shared.room.questions import OWNER
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_queue import _deps_done
from vera_shared.room.tasks import _locked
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
        # После #931 здесь вызвать transitions.return_to_queue с полями LEASE и HANDOFF.
        prior = row.status
        row.status, row.owner, row.updated_at = "open", None, now
        row.lease_holder, row.lease_until, row.pending_handoff_to = None, None, None
        row.auto_pickup = row.auto_pickup or not await pm_models.owner_assigned(s, row)
        await record_event(
            s, room=room, task_id=task_id, kind="unblocked", agent=AGENT, source_kind=SERVICE,
            fencing_token=row.fencing_token, text="После ответа владельца за сутки никто не взялся, карточка снова в очереди",
            data={"action": "returned_after_answer", "was": prior})
        await add_message(
            s, room=room, message_id=message_id, from_agent=AGENT, to_agent=ESCALATE_TO,
            task_id=task_id, status="request",
            body=f"Владелец ответил по просьбе, но сутки её никто не берёт. Назначь исполнителя: {task_id}")
        return True
