"""Исполнитель Офиса поверх одного воркера AIbroker (вариант D, владелец 13.12).

Сервер сам регистрирует экземпляр аренды (register_instance) и исполнителя
(office_hello) под отдельным принципалом `broker-*`, держит его живым вызовами сервисов
в процессе (без MCP), отвечает на пробы живости, пока брокер отвечает, и берёт оферы
через тот же CAS office_accept — только при свободной ёмкости профиля брокера, иначе
office_decline busy/quota. Доступ к проекту по-прежнему решает ProjectAccess
(в проде NoVerifiedAccess — accept отвечает not_allowed)."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.accept import office_accept, office_decline
from vera_shared.office.dispatch.canary import canary_projects
from vera_shared.office.executors.broker_access import WorkspaceChecks
from vera_shared.office.executors.broker_config import BrokerWorker, configured_access
from vera_shared.office.executors.broker_decline import (
    capacity_decline,
    quota_until,
    refusal_decline,
)
from vera_shared.office.executors.broker_evidence import DiscardEvidence, WorkspaceEvidenceSink
from vera_shared.office.executors.broker_journal import await_ends
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_repo import OfferedTask, offered_task
from vera_shared.office.executors.broker_run_state import (
    ActiveRun,
    LeaseHolder,
    with_publication,
)
from vera_shared.office.executors.broker_runs import (
    pump_run,
    release_run,
    release_settled,
    report,
)
from vera_shared.office.executors.broker_submit import submit_run
from vera_shared.office.ports.executor import DeclineReason, NotAllowed, OfferLost
from vera_shared.office.registry import enrollment, probing
from vera_shared.office.registry.directory import ProjectAccess
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.lease_instances import StaleInstance, register_instance
from vera_shared.room.task_errors import StaleLease

log = logging.getLogger(__name__)

MACHINE = "server"
#: как часто сверяется список свободных проектов брокера; пишется он только при изменении
CLAIM_EVERY_S = 10.0
#: сколько при остановке ждать конца отменённых прогонов
STOP_WAIT_S = 5.0


class BrokerExecutor:
    def __init__(self, worker: BrokerWorker, broker: BrokerJobs, *,
                 access: ProjectAccess | None = None,
                 evidence: WorkspaceEvidenceSink | None = None,
                 checks: WorkspaceChecks | None = None) -> None:
        self.worker, self._broker = worker, broker
        self._access = access if access is not None else configured_access()
        self._evidence = evidence or DiscardEvidence()
        self._checks = checks
        self.holder: LeaseHolder | None = None
        self.runs: dict[tuple[str, str], ActiveRun] = {}
        self._quota_until: datetime | None = None
        self._claimed: frozenset[str] = frozenset()
        self._claim_at = 0.0

    async def register(self) -> dict[str, Any]:
        w = self.worker
        issued = await register_instance(principal=w.principal, label=f"{w.runtime}@{MACHINE}",
                                         client_info={"runtime": w.runtime, "account": w.account_id})
        self.holder = LeaseHolder(w.principal, issued["instance"], issued["instance_id"],
                                  issued["epoch"], w.capability)
        return await self._hello()

    async def _hello(self, free: frozenset[str] | None = None) -> dict[str, Any]:
        w, h = self.worker, self._held()
        projects = self._claimed = await self._projects() if free is None else free
        self._claim_at = time.monotonic() + CLAIM_EVERY_S
        return await enrollment.office_hello(w.principal, h.instance, enrollment.HelloClaim(
            w.runtime, MACHINE, w.account_id, tuple(sorted(projects)), w.max_parallel))

    def _held(self) -> LeaseHolder:
        if self.holder is None:
            raise HelloRequired
        return self.holder

    async def _free(self) -> frozenset[str]:
        """Незанятые проекты, по которым бывают оферы: заявка вмещает не больше 32. На паузе
        квоты — ни одного: диспетчер не тратит на неё раунды и повторы карточки."""
        if self._paused():
            return frozenset()
        return (await self._broker.capacity(self.worker.capability)).projects & canary_projects()

    def _paused(self) -> bool:
        return self._quota_until is not None and datetime.now(UTC) < self._quota_until

    async def _projects(self) -> frozenset[str]:
        try:
            return await self._free()
        except BrokerRefused:
            return frozenset()

    async def _refresh_claim(self) -> None:
        """Диспетчер не предлагает карточки занятого проекта, поэтому заявка должна быть свежей."""
        if time.monotonic() < self._claim_at:
            return
        self._claim_at = time.monotonic() + CLAIM_EVERY_S
        try:
            free = await self._free()
        except BrokerRefused:
            return  # прежняя заявка: брокер не ответил, а не занял проекты
        if free != self._claimed:
            await self._hello(free)

    async def tick(self) -> dict[str, Any]:
        if self.holder is None:
            await self.register()
        try:
            waited = await probing.office_wait(self.worker.principal, self._held().instance)
        except StaleInstance:
            await self.register()
            return {"status": "reregistered"}
        except HelloRequired:
            await self._hello()
            return {"status": "rehello"}
        if self._checks is not None:
            self._checks.poke(self._held())
        for probe in waited["probes"]:
            await self._answer(probe)
        for offer in waited["offers"]:
            await self.consider(offer)
        await self.pump()
        await self._refresh_claim()
        return waited

    async def _answer(self, probe: dict[str, Any]) -> None:
        try:
            await self._broker.capacity(self.worker.capability)
        except BrokerRefused as exc:
            log.warning("%s: broker capacity refused (%s), probe left to expire",
                        self.worker.principal, exc.code)
            return
        await probing.office_probe_result(self.worker.principal, self._held().instance,
                                          probe["probe_id"], probe["challenge"])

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
        try:
            cap = await self._broker.capacity(w.capability)
            reason = capacity_decline(cap, len(self.runs), w.max_parallel, canary_projects())
        except BrokerRefused as exc:
            log.warning("%s: capacity refused (%s), offer %s declined", w.principal,
                        exc.code, offer_id)
            reason = refusal_decline(exc.code)
        if reason is not None:
            return await self._decline(offer_id, epoch, reason)
        try:
            acc = await office_accept(w.principal, h.instance, offer_id, epoch,
                                      access=self._access)
        except (OfferLost, NotAllowed) as exc:
            log.info("%s: offer %s not taken: %s", w.principal, offer_id, type(exc).__name__)
            return "lost"
        async with get_session() as s:  # задачу читаем только после подтверждённого accept
            task = await offered_task(s, h.instance_id, offer_id)
        run = ActiveRun(task.room if task else "main", acc.task_id, acc.fencing_token, run_id=0)
        if task is None or project_key_or_none(task.project) not in cap.projects:
            self._claim_at = 0.0
            await release_run(h, run, "open", "checkpoint: no broker workspace for the project",
                              "busy")
            return "no_workspace"
        if (task.room != "main" or task.project != acc.project
                or project_key_or_none(task.project) in {"personal", "family"}):
            await release_run(h, run, "blocked", "checkpoint: check broker project and room")
            return "out_of_scope"
        if (task.room, task.task_id) in self.runs:
            return "already_running"
        return await self._submit(task, acc.fencing_token)

    async def _submit(self, task: OfferedTask, fencing: int) -> str:
        w, h = self.worker, self._held()
        self._claim_at = 0.0
        result, run = await submit_run(h, w, self._broker, task, fencing)
        if run is not None:
            self.runs[(task.room, task.task_id)] = run
            try:
                await report(h, run, f"broker: прогон {run.run_id} поставлен ({w.capability})")
            except Exception as exc:  # прогон учтён: такт сам сверит аренду
                log.warning("start of run %s not reported: %s", run.run_id, type(exc).__name__)
        return result

    async def pump(self) -> None:
        h = self._held()
        for key, run in list(self.runs.items()):
            try:
                done = await pump_run(h, self._broker, run, self._evidence)
            except BrokerRefused as exc:
                log.warning("%s: events of run %s: %s", h.principal, run.run_id, exc.code)
                continue
            except Exception as exc:  # the run keeps its outcome; other runs still move
                log.warning("%s: run %s not settled (%s), will retry", h.principal, run.run_id,
                            type(exc).__name__)
                continue
            if run.outcome is not None and run.outcome.kind == "quota":
                self._quota_until = quota_until(run.outcome.not_before, datetime.now(UTC))
            if done:
                del self.runs[key]
                self._claim_at = 0.0

    async def _cancel(self, run: ActiveRun) -> None:
        try:
            await self._broker.cancel(run.run_id)
            run.cancelled = True
        except Exception as exc:
            log.warning("%s: cancel of run %s: %s", self.worker.principal, run.run_id,
                        type(exc).__name__)

    async def _release_stopped(self, h: LeaseHolder, run: ActiveRun) -> None:
        if run.outcome is not None and not run.active:
            await release_settled(h, run, run.outcome)
            return
        unsure = ("cancelled, but its end was not seen: verify" if run.cancelled
                  else "verify cancellation before retry")
        note = f"checkpoint: broker run {run.run_id}, seq {run.after_seq}, {unsure}"
        await release_run(h, run, "blocked", with_publication(run, "cancelled", note))

    async def stop(self) -> None:
        """Отзыв или остановка: прогоны отменяются, затем дочитываются и освобождаются с
        настоящим итогом. Конец прогона не виден — карточка blocked, а не повтор работы."""
        if self.holder is None:
            return
        if self._checks is not None:
            await self._checks.close()
        h, runs = self.holder, list(self.runs.values())
        going = [run for run in runs if run.active]
        await asyncio.gather(*(self._cancel(run) for run in going))
        await await_ends(self._broker, going, STOP_WAIT_S)
        for run in runs:
            try:
                await self._release_stopped(h, run)
            except StaleLease:
                log.warning("%s: lease of %s already lost", h.principal, run.task_id)
            except Exception as exc:  # still release the remaining runs
                log.warning("%s: release failed (%s)", h.principal, type(exc).__name__)
        self.runs.clear()
        await enrollment.office_state(h.principal, h.instance, "offline", "ok", None)
