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
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.inbox.policy import load_policy
from vera_shared.office.access_library import access_guide
from vera_shared.office.dispatch.accept import office_accept, office_decline
from vera_shared.office.dispatch.canary import canary_projects
from vera_shared.office.executors.broker_config import BrokerWorker, configured_access
from vera_shared.office.executors.broker_decline import (
    capacity_decline,
    quota_until,
    refusal_decline,
)
from vera_shared.office.executors.broker_evidence import DiscardEvidence, WorkspaceEvidenceSink
from vera_shared.office.executors.broker_port import (
    BrokerJobs,
    BrokerRefused,
    BrokerRunRequest,
)
from vera_shared.office.executors.broker_public import publish_message
from vera_shared.office.executors.broker_repo import OfferedTask, offered_task
from vera_shared.office.executors.broker_runs import (
    ActiveRun,
    LeaseHolder,
    lease_held,
    pump_run,
    release_run,
    report,
    settled,
)
from vera_shared.office.ports.executor import NotAllowed, OfferLost
from vera_shared.office.registry import enrollment, probing
from vera_shared.office.registry.directory import ProjectAccess
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.lease_instances import StaleInstance, register_instance
from vera_shared.room.task_errors import StaleLease

log = logging.getLogger(__name__)

MACHINE = "server"


def task_prompt(task: OfferedTask) -> str:
    guide = access_guide(task.project)
    parts = [f"Office task {task.task_id} (project {task.project})",
             f"Справочник доступов — {guide['url']}\n{guide['request']}", task.title or ""]
    if task.next_action:
        parts.append(task.next_action)
    if task.note:
        parts.append(task.note)
    return "\n\n".join(p for p in parts if p)[:20_000]


class BrokerExecutor:
    def __init__(self, worker: BrokerWorker, broker: BrokerJobs, *,
                 access: ProjectAccess | None = None,
                 evidence: WorkspaceEvidenceSink | None = None) -> None:
        self.worker, self._broker = worker, broker
        self._access = access if access is not None else configured_access()
        self._evidence = evidence or DiscardEvidence()
        self.holder: LeaseHolder | None = None
        self.runs: dict[tuple[str, str], ActiveRun] = {}
        self._quota_until: datetime | None = None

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
            log.warning("%s: broker capacity refused (%s), probe left to expire",
                        self.worker.principal, exc.code)
            return
        await probing.office_probe_result(self.worker.principal, self._held().instance,
                                          probe["probe_id"], probe["challenge"])

    async def consider(self, offer: dict[str, Any]) -> str:
        w, h = self.worker, self._held()
        offer_id, epoch = offer["offer_id"], offer["offer_epoch"]
        if self._quota_until is not None and datetime.now(UTC) < self._quota_until:
            # an Office cancel frees the broker slot, so its capacity no longer shows the limit
            await office_decline(w.principal, h.instance, offer_id, epoch, "quota")
            return "quota"
        try:
            cap = await self._broker.capacity(w.capability)
            reason = capacity_decline(cap, len(self.runs), w.max_parallel, canary_projects())
        except BrokerRefused as exc:
            log.warning("%s: capacity refused (%s), offer %s declined", w.principal,
                        exc.code, offer_id)
            reason = refusal_decline(exc.code)
        if reason is not None:
            await office_decline(w.principal, h.instance, offer_id, epoch, reason)
            return reason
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
        if (task.room != "main" or task.project != acc.project
                or project_key_or_none(task.project) in {"personal", "family"}):
            await release_run(h, run, "blocked", "checkpoint: check broker project and room")
            return "out_of_scope"
        if (task.room, task.task_id) in self.runs:
            return "already_running"
        return await self._submit(task, acc.fencing_token)

    async def _submit(self, task: OfferedTask, fencing: int) -> str:
        w, h = self.worker, self._held()
        run = ActiveRun(task.room, task.task_id, fencing, run_id=0)
        try:
            policy = await load_policy(task.project, w.principal)
            if not policy.allowed:
                await release_run(h, run, "open", "checkpoint: project or agent rules unavailable")
                return "policy_unavailable"
            if not await lease_held(h, run):
                return "lost"
            run.run_id = await self._broker.submit(BrokerRunRequest(
                capability=w.capability, account_id=w.account_id,
                project_key=project_key_or_none(task.project) or "",
                task_id=task.task_id, prompt=policy.prompt + "\n\n" + task_prompt(task),
                idempotency_key=f"office:{task.room}:{task.task_id}:{fencing}",
                model=w.model, publish_message=publish_message(task.task_id)))
        except BrokerRefused as exc:
            if exc.code == "unavailable":
                await release_run(h, run, "blocked", "checkpoint: verify broker submission before retry")
            else:
                await release_run(h, run, "open", f"checkpoint: broker refused the run ({exc.code})")
            return f"refused:{exc.code}"
        except (Exception, asyncio.CancelledError):
            await release_run(h, run, "blocked", "checkpoint: verify interrupted broker submission")
            raise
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
            except Exception as exc:  # the run keeps its outcome; other runs still move
                log.warning("%s: run %s not settled (%s), will retry", h.principal, run.run_id,
                            type(exc).__name__)
                continue
            if run.outcome is not None and run.outcome.kind == "quota":
                self._quota_until = quota_until(run.outcome.not_before, datetime.now(UTC))
            if done:
                del self.runs[key]

    async def _interrupt(self, run: ActiveRun) -> tuple[str, str]:
        status, outcome = "open", "executor stopped"
        try:
            await self._broker.cancel(run.run_id)
        except Exception as exc:
            status, outcome = "blocked", "verify cancellation before retry"
            log.warning("%s: cancel of run %s: %s", self.worker.principal, run.run_id,
                        type(exc).__name__)
        return status, f"checkpoint: broker run {run.run_id}, seq {run.after_seq}, {outcome}"

    async def stop(self) -> None:
        """Отзыв или остановка: прогоны отменяются, задачи возвращаются с чекпоинтом.
        Уже законченный прогон освобождается со своим итогом, а не как прерванный."""
        if self.holder is None:
            return
        h = self.holder
        for run in list(self.runs.values()):
            if run.outcome is not None and not run.active:
                status, note = settled(run, run.outcome)
            else:
                status, note = await self._interrupt(run)
            try:
                await release_run(h, run, status, note)
            except StaleLease:
                log.warning("%s: lease of %s already lost", h.principal, run.task_id)
            except Exception as exc:  # still cancel remaining runs
                log.warning("%s: release failed (%s)", h.principal, type(exc).__name__)
        self.runs.clear()
        await enrollment.office_state(h.principal, h.instance, "offline", "ok", None)
