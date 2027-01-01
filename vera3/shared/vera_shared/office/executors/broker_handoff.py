"""Ручная передача карточки серверному исполнителю (`room_task_handoff` на `broker-*`).

Второго диспетчера нет: тот же такт исполнителя принимает предложение тем же CAS
`handoff.accept` и ставит прогон тем же `_submit`, что офер и самоподбор. Что принять нельзя,
отклоняется сразу с причиной, и карточка остаётся у отправителя."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import delivered, pm_access
from vera_shared.office.dispatch.accept import ACCEPT_LEASE_S, _check_eligible
from vera_shared.office.executors.broker_answers import run_answers
from vera_shared.office.executors.broker_executor_state import LOGGER
from vera_shared.office.executors.broker_faults import WHOLE
from vera_shared.office.executors.broker_marks import CLAIMED_MODEL
from vera_shared.office.executors.broker_model import AstraUnavailable, ModelsBusy
from vera_shared.office.executors.broker_model_gate import ModelGate, model_gate
from vera_shared.office.executors.broker_port import BrokerCapacity, BrokerRefused
from vera_shared.office.executors.broker_repo import OfferedTask, open_submission
from vera_shared.office.executors.broker_reservations import Admission
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.full_brief import whole_step
from vera_shared.office.pick import reserve
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import registry_repo
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room import handoff
from vera_shared.room.comments import comment_texts
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.personal import is_personal
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.task_view import brief_apart
from vera_shared.timeutil import utc_naive_now

if TYPE_CHECKING:
    from vera_shared.office.executors.broker_intake import TaskIntake

log = logging.getLogger(LOGGER)


class _NotReady(handoff.HandoffError):
    """Исполнитель ещё не ответил на пробу: предложение ждёт следующего такта."""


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


def _admit(principal: str, access: ProjectAccess, room: Admission, gate: ModelGate | None):
    """Проверки офера брокера под блокировкой строки: готовность, запас лимита, доступ, место."""
    async def admit(s: AsyncSession, row: RoomTaskRow,
                    ident: LeaseIdentity | None) -> dict[str, Any]:
        if ident is None:
            raise _NotReady("нет экземпляра исполнителя")
        if row.status == "blocked":
            raise handoff.HandoffError("карточка заблокирована")
        if not await _deps_done(s, row):
            raise handoff.HandoffError("карточка ждёт другие карточки")
        if (await pickup_returns(s, row.room, row.task_id)).submitted:
            raise handoff.HandoffError("работа по карточке уже сдана")
        await hold_policy(s, exclusive=False)
        executor = await registry_repo.executor_for_update(s, ident.instance_id)
        now = utc_naive_now()
        if executor is None:
            raise _NotReady("экземпляра исполнителя нет в реестре")
        at = now.replace(tzinfo=UTC)
        keep = (await reserve.current(s)).percent
        if limits_exhausted(executor.quota_state, executor.limits or (), at, keep):
            raise handoff.HandoffError(
                f"quota_reserve: остаток лимита подписки меньше резерва {keep:g}%")
        project = access_key_or_none(row.project)
        grant = await policy_repo.current_grant(s, row.room, project) if project else None
        verified = await access.verified(ident.instance_id, ident.epoch, at, session=s)
        if (not pm_access.is_server(principal) or principal not in policy_repo.principals_of(grant)
                or project not in {access_key_or_none(p) for p in verified}):
            raise handoff.HandoffError(
                f"project_access_required: нет доступа исполнителя к проекту {row.project}")
        if executor.status != "ready":
            raise _NotReady("исполнитель ещё не готов")
        if not room.admits(None):
            raise handoff.HandoffError("на сервере нет места новому прогону")
        try:
            await _check_eligible(s, row, executor, principal, ident, now, access)
            model = await gate.reserve(s, row) if gate is not None else None
        except NotAllowed as exc:
            raise handoff.HandoffError(f"допуск не подтверждён: {exc}") from exc
        except (ModelsBusy, AstraUnavailable) as exc:
            raise handoff.HandoffError(f"модель: {exc}") from exc
        data = {"via": "broker_handoff", **await delivered.before_pickup(s, row, now),
                **({CLAIMED_MODEL: model} if model else {})}
        # прогон продолжают очередь и проверка CI: без автоподбора он встал бы после первого возврата
        if not row.auto_pickup:
            row.auto_pickup = True
            data["auto_pickup_enabled"] = True
        return data
    return admit


async def _offered(card: Waiting) -> OfferedTask:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (card.room, card.task_id))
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
                admit=_admit(w.principal, ex._access, room, gate))
        except _NotReady:
            return None
        except handoff.HandoffError as exc:
            return await _refuse(w.principal, card, offer_id, " ".join(str(exc).split())[:300])
    task = await _offered(card)
    async with get_session() as s:
        prior = await open_submission(s, task)
    await ex._submit(task, accepted["fencing_token"], prior, room)


async def take_handoffs(ex: TaskIntake) -> None:
    for card in await addressed(ex.worker.principal):
        try:
            await _take(ex, card)
        except handoff.HandoffError as exc:  # отправитель отозвал или предложил заново
            log.info("%s: передача изменилась: %s", ex.worker.principal, exc)
        except Exception as exc:  # одна карточка не останавливает такт и прогоны
            log.warning("%s: handoff not settled (%s), will retry", ex.worker.principal,
                        type(exc).__name__)
