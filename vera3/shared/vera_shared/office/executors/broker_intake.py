"""Как серверный исполнитель брокера берёт карточку и ставит прогон (broker_adapter.py).

Офер — через тот же CAS office_accept, только при свободной ёмкости профиля брокера, иначе
office_decline busy/quota. Карточки проектов OFFICE_SELF_PICKUP исполнитель берёт сам
(broker_pickup.py). Постановка прогона — submit_run (broker_submit.py); при расчёте перед ней всё
проверяется ещё раз (`_recheck`)."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.accept import office_accept, office_decline
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_decline import capacity_decline, refusal_decline
from vera_shared.office.executors.broker_executor_state import LOGGER, ExecutorState
from vera_shared.office.executors.broker_faults import WHOLE, note_refusal
from vera_shared.office.executors.broker_model import AstraUnavailable, ModelsBusy
from vera_shared.office.executors.broker_model_gate import model_gate
from vera_shared.office.executors.broker_pickup import pick_task, still_allowed
from vera_shared.office.executors.broker_port import BrokerRefused
from vera_shared.office.executors.broker_repo import (
    OfferedTask,
    Submission,
    offered_task,
    open_submission,
)
from vera_shared.office.executors.broker_reservations import UNGATED, Admission, offered_mark
from vera_shared.office.executors.broker_run_state import ActiveRun
from vera_shared.office.executors.broker_runs import release_run, report
from vera_shared.office.executors.broker_submit import submit_run
from vera_shared.office.ports.executor import DeclineReason, NotAllowed, OfferLost
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.office.self_pickup import self_pickup_projects
from vera_shared.room.personal import is_personal

log = logging.getLogger(LOGGER)

#: как часто свободный исполнитель сам смотрит в очередь (OFFICE_SELF_PICKUP)
PICK_EVERY_S = 15.0


class TaskIntake(ExecutorState):
    async def _decline(self, offer_id: str, epoch: int, reason: DeclineReason) -> str:
        try:
            await office_decline(self.worker.principal, self._held().instance, offer_id, epoch,
                                 reason)
        except OfferLost:  # брокер отвечал дольше срока офера: такт прогонов важнее
            log.info("%s: offer %s expired before the decline", self.worker.principal, offer_id)
        return reason

    async def consider(self, offer: dict[str, Any]) -> str:
        w, h = self.worker, self._held()
        offer_id, epoch = offer["offer_id"], offer["offer_epoch"]
        if self._paused():
            # an Office cancel frees the broker slot, so its capacity no longer shows the limit
            return await self._decline(offer_id, epoch, "quota")
        if WHOLE in (held := self._faults.held(datetime.now(UTC))):
            return await self._decline(offer_id, epoch, "disabled")
        try:
            cap = self._seen(await self._broker.capacity(w.capability))
            cap = replace(cap, projects=cap.projects - held)
            # при расчёте место проверяет допуск ниже: по свежим резервам и под блокировкой
            gated = self._board is not None and self._board.gated_for(self)
            limit = len(self.runs) + 1 if gated else self.parallel()
            reason = capacity_decline(cap, len(self.runs), limit, executor_projects())
        except BrokerRefused as exc:
            log.warning("%s: capacity refused (%s), offer %s declined", w.principal,
                        exc.code, offer_id)
            reason = refusal_decline(exc.code)
        if reason is not None:
            self._claim_at = 0.0
            return await self._decline(offer_id, epoch, reason)
        gate = await model_gate(w, self._broker)
        try:
            if gate is not None:
                await gate.check_offer(h.instance_id, offer_id)
        except (ModelsBusy, AstraUnavailable) as exc:
            log.info("%s: offer %s declined: %s", w.principal, offer_id, exc)
            return await self._decline(offer_id, epoch, "busy")
        async with self._admission() as room:
            if room != UNGATED and not room.admits(await offered_mark(h.instance_id, offer_id)):
                self._claim_at = 0.0
                return await self._decline(offer_id, epoch, "busy")
            try:
                acc = await office_accept(w.principal, h.instance, offer_id, epoch,
                                          access=self._access, gate=gate)
            except (OfferLost, NotAllowed, ModelsBusy, AstraUnavailable) as exc:
                log.info("%s: offer %s not taken: %s", w.principal, offer_id, type(exc).__name__)
                return "lost"
        async with get_session() as s:  # задачу читаем только после подтверждённого accept
            task = await offered_task(s, h.instance_id, offer_id)
            prior = await open_submission(s, task) if task is not None else None
        run = ActiveRun(task.room if task else "main", acc.task_id, acc.fencing_token, run_id=0)
        # проект может быть занят прежним прогоном самой карточки: сначала разбирается он
        if task is None or (prior is None
                            and access_key_or_none(task.project) not in cap.projects):
            self._claim_at = 0.0
            await release_run(h, run, "open", "checkpoint: no broker workspace for the project",
                              "busy")
            return "no_workspace"
        if (task.room != "main" or task.project != acc.project
                or is_personal(task)):
            await release_run(h, run, "blocked", "checkpoint: check broker project and room")
            return "out_of_scope"
        return await self._submit(task, acc.fencing_token, prior, room)

    async def _pick(self) -> str | None:
        """Берёт карточку сам, без офера; None — брать нечего или исполнитель занят."""
        w, h, now = self.worker, self._held(), datetime.now(UTC)
        held = self._faults.held(now)
        if (time.monotonic() < self._pick_at or self._paused() or WHOLE in held
                or self._full() or not self_pickup_projects()):
            return None
        self._pick_at = time.monotonic() + PICK_EVERY_S
        try:
            cap = self._seen(await self._broker.capacity(w.capability))
        except BrokerRefused as exc:
            log.warning("%s: capacity refused (%s), no pickup", w.principal, exc.code)
            return None
        if not cap.enabled or cap.free <= 0 or self._full():  # расчёт по свежей ёмкости
            return None
        gate = await model_gate(w, self._broker)
        async with self._admission() as room:
            picked = await pick_task(h, cap.projects - held, self._access, admission=room, gate=gate)
        if picked is None:
            return None
        result = await self._submit(picked.task, picked.fencing, picked.prior, room)
        if result in ("accepted", "adopted"):
            self._pick_at = 0.0  # свободный слот может остаться: следующий такт проверит сразу
        return result

    async def _submit(self, task: OfferedTask, fencing: int, prior: Submission | None,
                      room: Admission) -> str:
        w, h = self.worker, self._held()
        # прежняя аренда истекла, пока такт стоял: прогон доводится под новой
        self.runs.pop((task.room, task.task_id), None)
        self._claim_at = 0.0
        result, run = await submit_run(h, w, self._broker, task, fencing, prior,
                                       may_start=(room.fresh if prior is None else
                                                  room.resubmits(task.room, task.task_id)),
                                       recheck=self._recheck)
        if run is not None:
            self.runs[(task.room, task.task_id)] = run
        if result not in ("accepted", "adopted"):
            await note_refusal(self._faults, h, task.room, task.task_id,
                               access_key_or_none(task.project) or "", result)
            await self._save_pauses()
        elif run is not None:
            try:
                await report(h, run, f"broker: прогон {run.run_id} поставлен ({w.capability})"
                                    f"{run.pick.note if run.pick else ''}")
            except Exception as exc:  # прогон учтён: такт сам сверит аренду
                log.warning("start of run %s not reported: %s", run.run_id, type(exc).__name__)
        return result

    async def _recheck(self, task: OfferedTask, project: str,
                       again: bool) -> DeclineReason | None:
        """Перед самой постановкой, только при расчёте: ёмкость читается заново, и причина не
        ставить прогон возвращается. again — прогон того же ключа, его проект может быть занят им."""
        if self._board is None or not self._board.gated_for(self):
            return None
        try:
            cap = self._seen(await self._broker.capacity(self.worker.capability))
        except BrokerRefused as exc:
            return refusal_decline(exc.code)
        if not cap.enabled or not await still_allowed(self._held(), task.room, project,
                                                        self._access):
            return "disabled"
        if self._paused():
            return "quota"
        if project not in cap.projects and not again:
            return "busy"
        return None if await self._board.confirm(self, task.room, task.task_id) else "busy"
