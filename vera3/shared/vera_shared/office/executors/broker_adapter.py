"""Исполнитель Офиса поверх одного воркера AIbroker (вариант D, владелец 13.12).

Сервер сам регистрирует экземпляр аренды (register_instance) и исполнителя
(office_hello) под отдельным принципалом `broker-*`, держит его живым вызовами сервисов
в процессе (без MCP), отвечает на пробы живости, пока брокер отвечает, сам берёт карточки проектов
OFFICE_SELF_PICKUP (broker_pickup.py), а в остальных проектах берёт оферы
через тот же CAS office_accept — только при свободной ёмкости профиля брокера, иначе
office_decline busy/quota. Ручную передачу
room_task_handoff принимает broker_handoff.py тем же CAS handoff.accept. Доступ к проекту по-прежнему решает ProjectAccess
(в проде NoVerifiedAccess — accept отвечает not_allowed).

Здесь такт исполнителя, доведение прогонов и остановка. Части исполнителя: поля и пределы —
broker_executor_state.py, регистрация, заявка и пробы — broker_hello.py, учётка и лимиты —
broker_account_report.py, оферы, самоподбор и постановка — broker_intake.py."""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from vera_shared.office.executors.broker_decline import quota_until
from vera_shared.office.executors.broker_faults import note_end
from vera_shared.office.executors.broker_handoff import take_handoffs
from vera_shared.office.executors.broker_hello import HelloCycle
from vera_shared.office.executors.broker_intake import TaskIntake
from vera_shared.office.executors.broker_runs import pump_run
from vera_shared.office.executors.broker_stop import stop_runs
from vera_shared.office.registry import enrollment, probing
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.room.lease_check import StaleInstance

log = logging.getLogger(__name__)


class BrokerExecutor(HelloCycle, TaskIntake):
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
        await self._adopt()
        for offer in waited["offers"]:
            await self.consider(offer)
        await self.pump()
        await take_handoffs(self)
        await self._refresh_claim()
        await self._pick()
        await self._store_account()
        return waited

    async def pump(self) -> None:
        h = self._held()
        for key, run in list(self.runs.items()):
            try:
                done = await pump_run(h, self._broker, run, self._evidence)
            except Exception as exc:  # the run keeps its outcome; other runs still move
                log.warning("%s: run %s not settled (%s), will retry", h.principal, run.run_id,
                            type(exc).__name__)
                continue
            if run.outcome is not None and run.outcome.out_of_quota:
                until = quota_until(run.outcome.not_before, datetime.now(UTC))
                # соседний прогон без срока не сокращает уже названный
                self._quota_until = max(until, self._quota_until or until)
            if done and run.followed_by is not None:
                self.runs[key] = run.followed_by
            elif done:
                del self.runs[key]
                self._claim_at = self._pick_at = 0.0
                await note_end(self._faults, h, run)
                await self._save_pauses()

    async def stop(self, *, cancel: bool = False) -> None:
        """Прогоны остаются у брокера, их подхватит следующий цикл. cancel — исполнителя убрали из
        настройки: подхватить некому, прогоны отменяются и освобождаются с настоящим итогом."""
        if self.holder is None:
            return
        if self._checks is not None:
            await self._checks.close()
        h = self.holder
        if cancel:
            await stop_runs(h, self._broker, list(self.runs.values()))
        self.runs.clear()
        await enrollment.office_state(h.principal, h.instance, "offline", "ok", None)
