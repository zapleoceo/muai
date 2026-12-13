"""Исполнитель Офиса поверх одного воркера AIbroker (вариант D, владелец 13.12).

Сервер сам регистрирует экземпляр аренды (register_instance) и исполнителя
(office_hello) под отдельным принципалом `broker-*`, держит его живым вызовами сервисов
в процессе (без MCP), отвечает на пробы живости, пока брокер отвечает, и берёт оферы
через тот же CAS office_accept — только при свободной ёмкости профиля брокера, иначе
office_decline busy/quota. Доступ к проекту по-прежнему решает ProjectAccess
(в проде NoVerifiedAccess — accept отвечает not_allowed)."""
from __future__ import annotations

import logging
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.accept import office_accept, office_decline
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_evidence import DiscardEvidence, WorkspaceEvidenceSink
from vera_shared.office.executors.broker_port import (
    BrokerCapacity,
    BrokerJobs,
    BrokerRefused,
    BrokerRunRequest,
)
from vera_shared.office.executors.broker_repo import OfferedTask, offered_task
from vera_shared.office.executors.broker_runs import (
    ActiveRun,
    LeaseHolder,
    pump_run,
    release_run,
    report,
)
from vera_shared.office.ports.executor import DeclineReason, NotAllowed, OfferLost
from vera_shared.office.registry import enrollment, probing
from vera_shared.office.registry.directory import NoVerifiedAccess, ProjectAccess
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.lease_instances import StaleInstance, register_instance
from vera_shared.room.task_errors import StaleLease

log = logging.getLogger(__name__)

MACHINE = "server"


def capacity_decline(cap: BrokerCapacity, active: int,
                     max_parallel: int) -> DeclineReason | None:
    """До accept офер непрозрачен (#8939): решаем только по свободному слоту брокера;
    проект сверяется после accept (no_workspace → fenced release)."""
    if not cap.enabled:
        return "other"
    if active >= max_parallel:
        return "busy"
    if cap.free <= 0:
        return "quota" if cap.waiting_quota > 0 else "busy"
    return None


def task_prompt(task: OfferedTask) -> str:
    parts = [f"Office task {task.task_id} (project {task.project})", task.title or ""]
    if task.note:
        parts.append(task.note)
    return "\n\n".join(p for p in parts if p)[:20_000]


class BrokerExecutor:
    def __init__(self, worker: BrokerWorker, broker: BrokerJobs, *,
                 access: ProjectAccess | None = None,
                 evidence: WorkspaceEvidenceSink | None = None) -> None:
        self.worker, self._broker = worker, broker
        self._access = access or NoVerifiedAccess()
        self._evidence = evidence or DiscardEvidence()
        self.holder: LeaseHolder | None = None
        self.runs: dict[tuple[str, str], ActiveRun] = {}

    async def register(self) -> dict[str, Any]:
        w = self.worker
        issued = await register_instance(principal=w.principal, label=f"{w.runtime}@{MACHINE}",
                                         client_info={"runtime": w.runtime, "account": w.account_id})
        self.holder = LeaseHolder(w.principal, issued["instance"], issued["instance_id"],
                                  issued["epoch"], w.capability)
        return await self._hello()

    async def _hello(self) -> dict[str, Any]:
        w, h = self.worker, self._held()
        projects = await self._projects()
        return await enrollment.office_hello(w.principal, h.instance, enrollment.HelloClaim(
            w.runtime, MACHINE, w.account_id, tuple(sorted(projects)), w.max_parallel))

    def _held(self) -> LeaseHolder:
        if self.holder is None:
            raise HelloRequired
        return self.holder

    async def _projects(self) -> frozenset[str]:
        try:
            return (await self._broker.capacity(self.worker.capability)).projects
        except BrokerRefused:
            return frozenset()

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
        for probe in waited["probes"]:
            await self._answer(probe)
        for offer in waited["offers"]:
            await self.consider(offer)
        await self.pump()
        return waited

    async def _answer(self, probe: dict[str, Any]) -> None:
        try:
            await self._broker.capacity(self.worker.capability)
        except BrokerRefused as exc:
            log.warning("%s: broker unreachable (%s), probe left unanswered",
                        self.worker.principal, exc.code)
            return
        await probing.office_probe_result(self.worker.principal, self._held().instance,
                                          probe["probe_id"], probe["challenge"])

    async def consider(self, offer: dict[str, Any]) -> str:
        w, h = self.worker, self._held()
        offer_id, epoch = offer["offer_id"], offer["offer_epoch"]
        cap: BrokerCapacity | None = None
        try:
            cap = await self._broker.capacity(w.capability)
            reason = capacity_decline(cap, len(self.runs), w.max_parallel)
        except BrokerRefused:
            reason = "busy"
        if reason is not None or cap is None:
            await office_decline(w.principal, h.instance, offer_id, epoch, reason or "busy")
            return reason or "busy"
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
            await release_run(h, run, "open", "checkpoint: no broker workspace for the project")
            return "no_workspace"
        return await self._submit(task, acc.fencing_token)

    async def _submit(self, task: OfferedTask, fencing: int) -> str:
        w, h = self.worker, self._held()
        run = ActiveRun(task.room, task.task_id, fencing, run_id=0)
        try:
            run.run_id = await self._broker.submit(BrokerRunRequest(
                capability=w.capability, account_id=w.account_id,
                project_key=project_key_or_none(task.project) or "",
                task_id=task.task_id, prompt=task_prompt(task),
                idempotency_key=f"office:{task.room}:{task.task_id}:{fencing}"))
        except BrokerRefused as exc:
            await release_run(h, run, "open", f"checkpoint: broker refused the run ({exc.code})")
            return f"refused:{exc.code}"
        self.runs[(task.room, task.task_id)] = run
        await report(h, run, f"broker: прогон {run.run_id} поставлен ({w.capability})")
        return "accepted"

    async def pump(self) -> None:
        h = self._held()
        for key, run in list(self.runs.items()):
            try:
                done = await pump_run(h, self._broker, run, self._evidence)
            except BrokerRefused as exc:
                log.warning("%s: events of run %s: %s", h.principal, run.run_id, exc.code)
                continue
            if done:
                del self.runs[key]

    async def stop(self) -> None:
        """Отзыв или остановка: прогоны отменяются, задачи возвращаются с чекпоинтом."""
        if self.holder is None:
            return
        h = self.holder
        for run in list(self.runs.values()):
            try:
                await self._broker.cancel(run.run_id)
            except BrokerRefused as exc:
                log.warning("%s: cancel of run %s: %s", h.principal, run.run_id, exc.code)
            try:
                await release_run(h, run, "open", f"checkpoint: broker run {run.run_id}, "
                                  f"seq {run.after_seq}, executor stopped")
            except StaleLease:
                log.warning("%s: lease of %s already lost", h.principal, run.task_id)
        self.runs.clear()
        await enrollment.office_state(h.principal, h.instance, "offline", "ok", None)
