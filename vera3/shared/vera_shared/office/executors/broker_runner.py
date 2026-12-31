"""Цикл серверных исполнителей брокера под флагом OFFICE_BROKER_EXECUTORS.

Флаг и настройки Студии читаются на каждом такте: пусто — ни регистрации, ни клиента брокера, ни вызовов;
снятая запись — исполнитель останавливается (прогоны отменяются, задачи возвращаются
с чекпоинтом, статус offline). Выкладка и смена модели прогоны не отменяют: их доводит новый цикл. Сбой одного исполнителя не валит остальных. Проверка
доступа к проекту (OFFICE_BROKER_PROJECT_ACCESS) выбирается один раз при создании цикла:
неверное значение или отсутствующая реализация роняют старт, а не такт."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from vera_shared.office.executors.broker_access import WorkspaceChecks
from vera_shared.office.executors.broker_adapter import BrokerExecutor
from vera_shared.office.executors.broker_ci import CiWatch
from vera_shared.office.executors.broker_config import configured_access, configured_workers
from vera_shared.office.executors.broker_evidence import WorkspaceEvidenceSink
from vera_shared.office.executors.broker_port import BrokerJobs
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.executors.developer_settings import current_workers
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry.directory import NoVerifiedAccess

log = logging.getLogger(__name__)

TICK_S = 2.0


class BrokerExecutors:
    def __init__(self, broker_factory: Callable[[], BrokerJobs], *,
                 access: ProjectAccess | None = None,
                 evidence: WorkspaceEvidenceSink | None = None,
                 board: ScaleBoard | None = None) -> None:
        self._factory, self._evidence = broker_factory, evidence
        self._access = access if access is not None else configured_access()
        self._prove = access is None and not isinstance(self._access, NoVerifiedAccess)
        self._broker: BrokerJobs | None = None
        self.executors: dict[str, BrokerExecutor] = {}
        self._ci = CiWatch()
        #: OFFICE_BROKER_AUTOSCALE и его настройки читаются здесь: ошибка роняет старт
        self.board = board if board is not None else ScaleBoard()

    async def reconcile(self) -> dict[str, BrokerExecutor]:
        # The optional Kimi entry never starts without the shared reservation lock and real
        # attested repository access; older/unconfigured Brokers also fail the capacity gate.
        workers = {w.principal: w for w in await current_workers()
                   if w.capability != "agent:opencode" or (self.board.mode in ("on", "shadow") and self._prove)}
        for principal in [p for p, ex in self.executors.items()
                          if workers.get(p) != ex.worker]:
            self.board.leave(principal)
            await self.executors.pop(principal).stop(cancel=principal not in workers)
        if workers and self._broker is None:
            self._broker = self._factory()
        for principal, worker in workers.items():
            if principal not in self.executors and self._broker is not None:
                checks = WorkspaceChecks(self._broker, self._access) if self._prove else None
                self.executors[principal] = ex = BrokerExecutor(
                    worker, self._broker, access=self._access, evidence=self._evidence,
                    checks=checks, board=self.board)
                self.board.join(ex)
        return self.executors

    async def tick(self) -> None:
        self.board.sample()
        await self.board.refresh()
        await self.board.flush_log()
        for principal, ex in list((await self.reconcile()).items()):
            try:
                await ex.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("broker executor %s: tick failed (%s)", principal, type(exc).__name__)
        if self.executors:
            try:
                await self._ci.poke()
            except Exception as exc:
                log.warning("CI of handed in cards: %s", type(exc).__name__)

    async def stop(self) -> None:
        executors, self.executors = self.executors, {}
        for principal in executors:
            self.board.leave(principal)
        try:
            kept = {w.principal for w in configured_workers()}
        except ValueError:  # опечатка в настройке — не отзыв исполнителя
            kept = set(executors)
        results = await asyncio.gather(*(ex.stop(cancel=principal not in kept)
                                         for principal, ex in executors.items()), return_exceptions=True)
        for principal, result in zip(executors, results, strict=True):
            if isinstance(result, BaseException):
                log.warning("broker executor %s: stop failed (%s)", principal, type(result).__name__)

    async def run_forever(self) -> None:
        try:
            while True:
                await self.tick()
                await asyncio.sleep(TICK_S)
        finally:
            await self.stop()
