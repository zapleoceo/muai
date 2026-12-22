"""Один визит разработчика. Очередь остаётся единственным местом автоназначения."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.dispatch.delivery import deliverable_offers
from vera_shared.office.pm_presence import PULSE_INTERVAL_S, listening_at
from vera_shared.office.registry.passport import passport_missing
from vera_shared.office.registry.rows import readiness_of
from vera_shared.room import attention, task_queue
from vera_shared.room.claim_gate import answered_questions
from vera_shared.room.lease_instances import LeaseIdentity, verified_for_update
from vera_shared.room.question_view import only_pm_answered
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_view import task_dict
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
PM_NOTE = "Ответ PM не заменяет согласие владельца."


async def _held(s, room, agent, identity, project, now):
    query = select(Task).where(
        Task.room == room, Task.lease_holder == agent, Task.holder_instance == identity.instance_id,
        Task.holder_epoch <= identity.epoch, Task.lease_until > now,
        Task.status.not_in(task_queue.FINAL_STATUSES))
    if project is not None:
        query = query.where(Task.project == project)
    task = await s.scalar(query.order_by(Task.priority, Task.created_at, Task.task_id).limit(1))
    if task is None:
        return None
    if task.holder_epoch < identity.epoch:
        return {"action": "rebind", "task": None, "task_id": task.task_id, "next_step": "room_task_claim",
                "reason": "Подтвердите прежнюю аренду через room_task_claim с текущим экземпляром."}
    state = (await attention_map(s, [task], now))[room, task.task_id]
    if state.state == attention.ANSWERED:
        reason = ("Прочитайте ответ PM и подтвердите чтение через room_task_answer_ack. " + PM_NOTE
                  if only_pm_answered(await answered_questions(s, task)) else
                  "Прочитайте ответ владельца и подтвердите чтение через room_task_answer_ack.")
    elif state.state in (attention.IN_PROGRESS, attention.STALE_PROGRESS):
        reason = "Проверьте последний отчёт и продолжите работу по действующей аренде."
    else:
        reason = state.label_ru
    return {"action": "continue", "task": task_dict(task), "reason": reason, "state": state.state}


async def _offer(s, room, identity, now):
    executor = await s.get(OfficeExecutorRow, identity.instance_id)
    if (not executor or executor.epoch != identity.epoch
            or not readiness_of(executor).is_ready(now.replace(tzinfo=UTC))
            or await passport_missing(s, executor)):
        return None
    offers = await deliverable_offers(s, identity.instance_id, now, room=room)
    if offers:
        return {"action": "accept_offer", "task": None, **offers[0],
                "reason": "Примите адресное предложение через office_accept до начала работы."}
    return None


class Visit:
    """Повторный запрос того же экземпляра не берёт вторую задачу при гонке."""

    def __init__(self, room, agent, instance, project):
        self.room, self.agent, self.instance, self.project = room, agent, instance, project
        self.result = None
        self.reasons = set()

    async def check(self, s):
        row = await verified_for_update(s, self.agent, self.instance)
        identity = LeaseIdentity(row.instance_id, row.epoch)
        now = utc_naive_now()
        self.result = await _held(s, self.room, self.agent, identity, self.project, now)
        # Оферы непрозрачны. Нельзя угадывать проект через фильтр ответа.
        if not self.result and self.project is None:
            self.result = await _offer(s, self.room, identity, now)
        return identity


async def visit_work(*, room: str, agent: str, instance: str, project: str | None,
                     lease_seconds: int, session: str | None, account: str | None) -> dict:
    visit = Visit(room, agent, instance, project)
    async with get_session() as s:
        await visit.check(s)
        if visit.result:
            return visit.result
    task = await task_queue.next_task(room=room, agent=agent, project=project, instance=instance,
                                      session=session, account=account, lease_seconds=lease_seconds,
                                      visit=visit)
    if task:
        answers = task.get("answered_questions")
        if only_pm_answered(answers or []):
            return {"action": "claimed", "task": task,
                    "reason": "Задача принята. Прочитайте ответ PM в answered_questions и подтвердите его "
                              "через room_task_answer_ack. " + PM_NOTE}
        return {"action": "claimed", "task": task,
                "reason": "Задача принята. " + (
                    "Прочитайте ответ владельца в answered_questions и подтвердите его "
                    "через room_task_answer_ack." if answers
                    else "Проверьте условия и начните работу.")}
    if visit.result:
        return visit.result
    reason = "Нет свободных задач для автоматической выдачи в выбранной очереди."
    if visit.reasons:
        reason = "Выдачу ограничивают " + ", ".join(sorted(visit.reasons)) + "."
    return {"action": "wait", "task": None, "reason": reason}


async def idle_hint(room, actor, instance, session, reported) -> bool:
    """At most one bounded, non-claiming probe per listener pulse, even across replicas."""
    visit = Visit(room, actor, instance, None)
    try:
        async with asyncio.timeout(1.5):
            async with get_session() as db:
                row = await verified_for_update(db, actor, instance)
                info = row.client_info or {}
                now = utc_naive_now()
                if (info.get("session") != session or not reported({**info, "epoch": row.epoch})
                        or not listening_at(info, row.epoch, room, now)):
                    return False
                previous = info.get("_work_probe")
                if (isinstance(previous, dict) and previous.get("epoch") == row.epoch
                        and previous.get("until", "") > now.isoformat()):
                    return False
                row.client_info = {**info, "_work_probe": {
                    "epoch": row.epoch, "until": (now + timedelta(seconds=PULSE_INTERVAL_S)).isoformat()}}
                await visit.check(db)
                await db.commit()
            if not visit.result:
                available = await task_queue.next_task(
                    room=room, agent=actor, session=session, instance=instance, project=None,
                    account=None, lease_seconds=0, visit=visit, probe_only=True)
                if available:
                    return True
            return bool(visit.result and visit.result["action"] in {"accept_offer", "rebind"})
    except TimeoutError:
        return False
    except SQLAlchemyError as exc:
        # A failed probe must not withhold messages that are already read for the caller.
        log.warning("work hint probe failed: %s", type(exc).__name__)
        return False
