"""Один визит разработчика. Очередь остаётся единственным местом автоназначения."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import batch_capacity
from vera_shared.office.batch_claims import BATCH, held_batch
from vera_shared.office.batches import batch_mode
from vera_shared.office.dispatch.delivery import deliverable_offers
from vera_shared.office.dispatch.offer_batches import KEY
from vera_shared.office.pm_presence import PULSE_INTERVAL_S, listening_at
from vera_shared.office.registry.rows import readiness_of
from vera_shared.room import attention, task_queue, task_status
from vera_shared.room.claim_gate import answered_questions
from vera_shared.room.lease_check import LeaseIdentity, verified_for_update
from vera_shared.room.privacy import visible
from vera_shared.room.question_view import answered_instead
from vera_shared.room.task_attention import actionable_leases, attention_map
from vera_shared.room.task_view import task_dict
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
NOT_CONSENT = "Это не согласие владельца."
IN_TURN = "Вместе с ней выданы смежные карточки, их порядок и номера захвата в batch.cards."


async def _held(s, room, agent, identity, project, now):
    query = select(Task).where(
        Task.room == room, Task.lease_holder == agent, Task.holder_instance == identity.instance_id,
        Task.holder_epoch <= identity.epoch, Task.lease_until > now,
        Task.status.not_in(task_status.FINAL_STATUSES), visible(Task.room, Task.task_id))
    if project is not None:
        query = query.where(Task.project == project)
    ordered = query.order_by(Task.priority, Task.created_at, Task.task_id)
    parked = False
    if project is None and batch_mode() == "on":
        held = list(await s.scalars(ordered))
        active = await actionable_leases(s, held, now, identity.epoch)
        parked = bool(held and not active)
        task = next(iter(active or held), None)
    else:
        task = await s.scalar(ordered.limit(1))
    if task is None:
        return None, False
    if task.holder_epoch < identity.epoch:
        return {"action": "rebind", "task": None, "task_id": task.task_id, "next_step": "room_task_claim",
                "reason": "Подтвердите прежнюю аренду через room_task_claim с текущим экземпляром."}, False
    state = (await attention_map(s, [task], now))[room, task.task_id]
    if state.state == attention.ANSWERED:
        instead = answered_instead(await answered_questions(s, task))
        reason = (f"Прочитайте ответ {instead or 'владельца'} и подтвердите чтение через room_task_answer_ack."
                  + (f" {NOT_CONSENT}" if instead else ""))
    elif state.state in (attention.IN_PROGRESS, attention.STALE_PROGRESS):
        reason = "Проверьте последний отчёт и продолжите работу по действующей аренде."
    else:
        reason = state.label_ru
    return {"action": "continue", "task": task_dict(task), "reason": reason, "state": state.state}, (
        parked and state.state == attention.WAITING
    )


async def _offer(s, room, identity, now):
    executor = await s.get(OfficeExecutorRow, identity.instance_id)
    if (not executor or executor.epoch != identity.epoch
            or not readiness_of(executor).is_ready(now.replace(tzinfo=UTC))):
        return None
    offers = await deliverable_offers(s, identity.instance_id, now, room=room)
    if offers:
        return {"action": "accept_offer", "task": None, **offers[0],
                "reason": "Примите адресное предложение через office_accept до начала работы."
                          + (f" {offers[0][KEY]['rule']}" if KEY in offers[0] else "")}
    return None


class Visit:
    """Повторный запрос того же экземпляра не берёт вторую задачу при гонке."""

    def __init__(self, room, agent, instance, project):
        self.room, self.agent, self.instance, self.project = room, agent, instance, project
        self.result = None
        self.reasons = set()
        self.row = None  # kept, so the locked instance is not read twice

    async def check(self, s):
        self.row = row = await verified_for_update(s, self.agent, self.instance)
        identity = LeaseIdentity(row.instance_id, row.epoch)
        now = utc_naive_now()
        self.result, parked = await _held(s, self.room, self.agent, identity, self.project, now)
        # Оферы непрозрачны. Нельзя угадывать проект через фильтр ответа.
        if (not self.result or parked) and self.project is None:
            self.result = await _offer(s, self.room, identity, now) or self.result
        return identity


async def _with_batch(s, visit: Visit, batch: int | None) -> dict:
    """The same request again: the batch in hand is shown once more, nothing new is taken."""
    result = visit.result
    if not batch or batch_mode() != "on" or result["action"] != "continue":
        return result
    row = await s.get(Task, (visit.room, result["task"]["task_id"]))
    given = row and await held_batch(s, row, utc_naive_now())
    return {**result, **({BATCH: given} if given else {})}


async def visit_work(*, room: str, agent: str, instance: str, project: str | None,
                     lease_seconds: int, session: str | None, account: str | None,
                     batch: int | None = None) -> dict:
    visit = Visit(room, agent, instance, project)
    async with get_session() as s:
        await visit.check(s)
        # locked by the check above, so two requests at once agree on the number
        batch = batch_capacity.settle(visit.row, batch)
        if visit.result:
            return await _with_batch(s, visit, batch)
    told = str if batch else batch_capacity.invited
    held_back: dict[str, str] = {}
    task = await task_queue.next_task(room=room, agent=agent, project=project, instance=instance,
                                      session=session, account=account, lease_seconds=lease_seconds,
                                      visit=visit, batch=batch, held_back=held_back)
    if task:
        given = task.pop(BATCH, None)
        answers = task.get("answered_questions")
        instead = answered_instead(answers or [])
        return {"action": "claimed", "task": task, **({BATCH: given} if given else {}),
                "reason": told("Задача принята. " + (f"{IN_TURN} " if given and given["tasks"] else "") + (
                    f"Прочитайте ответ {instead or 'владельца'} в answered_questions и подтвердите его "
                    "через room_task_answer_ack." + (f" {NOT_CONSENT}" if instead else "") if answers
                    else "Проверьте условия и начните работу."))}
    if visit.result:
        async with get_session() as s:
            return await _with_batch(s, visit, batch)
    if held_back:
        return {"action": "wait", "task": None, **held_back}
    reason = "Нет свободных задач для автоматической выдачи в выбранной очереди."
    if visit.reasons:
        reason = "Выдачу ограничивают " + ", ".join(sorted(visit.reasons)) + "."
    return {"action": "wait", "task": None, "reason": told(reason)}


async def idle_hint(room, actor, instance, session, *, news: datetime | None = None) -> bool:
    """At most one bounded, non-claiming probe per listener pulse, even across replicas.

    news: when a new free card appeared. It gets its own probe at once, but only one."""
    visit = Visit(room, actor, instance, None)
    try:
        async with asyncio.timeout(1.5):
            async with get_session() as db:
                row = await verified_for_update(db, actor, instance)
                info = row.client_info or {}
                now = utc_naive_now()
                if (info.get("session") != session
                        or not listening_at(info, row.epoch, room, now)):
                    return False
                previous = info.get("_work_probe")
                if isinstance(previous, dict) and previous.get("epoch") == row.epoch:
                    quiet = news + timedelta(seconds=PULSE_INTERVAL_S) if news else now
                    if previous.get("until", "") > quiet.isoformat():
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
