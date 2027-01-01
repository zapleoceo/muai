"""Ручная передача карточки серверному исполнителю (`room_task_handoff` на `broker-*`).

Второго диспетчера нет: тот же такт исполнителя принимает предложение тем же CAS
`handoff.accept` и ставит прогон тем же `_submit`, что офер и самоподбор. Что принять нельзя,
отклоняется сразу с причиной, и карточка остаётся у отправителя. Проверки под блокировкой
строки — broker_handoff_admit.py."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.accept import ACCEPT_LEASE_S
from vera_shared.office.executors.broker_answers import run_answers
from vera_shared.office.executors.broker_executor_state import LOGGER
from vera_shared.office.executors.broker_faults import WHOLE
from vera_shared.office.executors.broker_handoff_admit import NotReady, admission_check
from vera_shared.office.executors.broker_model_gate import model_gate
from vera_shared.office.executors.broker_port import BrokerCapacity, BrokerRefused
from vera_shared.office.executors.broker_repo import OfferedTask, open_submission
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.full_brief import whole_step
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room import handoff
from vera_shared.room.comments import comment_texts
from vera_shared.room.personal import is_personal
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.task_view import brief_apart

if TYPE_CHECKING:
    from vera_shared.office.executors.broker_intake import TaskIntake

log = logging.getLogger(LOGGER)


@dataclass(frozen=True)
class Waiting:
    room: str
    task_id: str
    project: str | None
    personal: bool


async def addressed(principal: str) -> list[Waiting]:
    """Незакрытые карточки, переданные этому принципалу и ждущие приёма."""
    task = RoomTaskRow
    async with get_session() as s:
        rows = await s.scalars(select(task).where(
            task.pending_handoff_to == principal, task.status.not_in(FINAL_STATUSES),
        ).order_by(task.priority, task.created_at, task.task_id))
        return [Waiting(row.room, row.task_id, access_key_or_none(row.project), is_personal(row))
                for row in rows]


def _no_slot(card: Waiting, cap: BrokerCapacity, held: frozenset[str], active: int,
             limit: int) -> str | None:
    if not cap.enabled:
        return "профиль исполнителя в Брокере выключен"
    if active >= limit:
        return "все места исполнителя заняты"
    if cap.free <= 0:
        return ("лимит подписки исчерпан" if cap.waiting_quota > 0
                else "в Брокере нет свободного места")
    if card.project not in cap.projects - held:
        return f"каталог проекта {card.project} занят или не настроен в Брокере"
    return None


async def _offered(card: Waiting) -> OfferedTask:
    async with get_session() as s:
        row = await s.get_one(RoomTaskRow, (card.room, card.task_id))
        return OfferedTask(
            "", 0, card.room, card.task_id, row.project, row.title, row.note,
            await whole_step(s, card.room, card.task_id, row.next_action),
            steps=tuple(row.steps or ()),
            rework=(await pickup_returns(s, card.room, card.task_id)).rework_brief(),
            answers=await run_answers(s, row), brief=brief_apart(row),
            comments=await comment_texts(s, row))


async def _refuse(principal: str, card: Waiting, offer_id: str | None, why: str) -> None:
    await handoff.decline(room=card.room, task_id=card.task_id, agent=principal,
                          reason=why, offer_id=offer_id, tell_sender=True)
    if not card.personal:
        log.info("%s: передача %s отклонена: %s", principal, card.task_id, why)


async def _take(ex: TaskIntake, card: Waiting) -> None:
    w, h = ex.worker, ex._held()
    offer_id = await handoff.active_offer_id(card.room, card.task_id, w.principal)
    held = ex._faults.held(datetime.now(UTC))
    if card.room != "main" or card.personal or card.project is None:
        why = "личные карточки, другие комнаты и карточки без проекта сервер не берёт"
        return await _refuse(w.principal, card, offer_id, why)
    if ex._paused():
        return await _refuse(w.principal, card, offer_id, "лимит подписки исчерпан")
    if WHOLE in held:
        return await _refuse(w.principal, card, offer_id, "исполнитель на паузе после сбоев")
    try:
        cap = ex._seen(await ex._broker.capacity(w.capability))
    except BrokerRefused as exc:
        return await _refuse(w.principal, card, offer_id, f"Брокер не ответил ({exc.code})")
    gated = ex._board is not None and ex._board.gated_for(ex)
    limit = len(ex.runs) + 1 if gated else ex.parallel()  # при расчёте место решает допуск
    if why := _no_slot(card, cap, held, len(ex.runs), limit):
        return await _refuse(w.principal, card, offer_id, why)
    gate = await model_gate(w, ex._broker)
    async with ex._admission() as room:
        try:
            accepted = await handoff.accept(
                room=card.room, task_id=card.task_id, agent=w.principal, offer_id=offer_id,
                instance=h.instance, lease_seconds=ACCEPT_LEASE_S,
                admit=admission_check(w.principal, ex._access, room, gate))
        except NotReady:
            return None
        except handoff.HandoffError as exc:
            return await _refuse(w.principal, card, offer_id, " ".join(str(exc).split())[:300])
    task = await _offered(card)
    async with get_session() as s:
        prior = await open_submission(s, task)
    await ex._submit(task, accepted["fencing_token"], prior, room)
    return None


async def take_handoffs(ex: TaskIntake) -> None:
    for card in await addressed(ex.worker.principal):
        try:
            await _take(ex, card)
        except handoff.HandoffError as exc:  # отправитель отозвал или предложил заново
            log.info("%s: передача изменилась: %s", ex.worker.principal, exc)
        except Exception as exc:  # одна карточка не останавливает такт и прогоны
            log.warning("%s: handoff not settled (%s), will retry", ex.worker.principal,
                        type(exc).__name__)
