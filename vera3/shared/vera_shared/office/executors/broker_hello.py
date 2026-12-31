"""Регистрация серверного исполнителя брокера, заявка проектов и пробы живости (broker_adapter.py).

Сервер сам регистрирует экземпляр аренды (register_instance) и исполнителя (office_hello), сверяет
заявку свободных проектов с брокером раз в `CLAIM_EVERY_S`, подхватывает прогоны остановленного
цикла (broker_adopt.py) и отвечает на пробы, только пока брокер отвечает."""
from __future__ import annotations

import logging
import time
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_account_report import AccountReports, account_profile
from vera_shared.office.executors.broker_adopt import adopt_left, cancel_closed
from vera_shared.office.executors.broker_claim import CLOSED, NO_ROOM
from vera_shared.office.executors.broker_executor_state import CLAIM_EVERY_S, LOGGER
from vera_shared.office.executors.broker_faults import WHOLE
from vera_shared.office.executors.broker_port import BrokerRefused
from vera_shared.office.executors.broker_run_state import LeaseHolder
from vera_shared.office.executors.broker_run_store import QUOTA, load_pauses
from vera_shared.office.registry import enrollment, probing
from vera_shared.room.lease_instances import register_instance

log = logging.getLogger(LOGGER)

MACHINE = "server"
#: office_executors.max_parallel: CHECK BETWEEN 1 AND 16
HELLO_PARALLEL_MAX = 16


class HelloCycle(AccountReports):
    async def register(self) -> dict[str, Any]:
        w = self.worker
        pauses = await load_pauses(w.principal, w.account_id)
        self._quota_until = pauses.pop(QUOTA, (None, 0))[0]
        self._faults.restore(pauses)
        issued = await register_instance(principal=w.principal, label=w.display_name,
                                         client_info={"runtime": w.runtime, "account": w.account_id})
        self.holder = LeaseHolder(w.principal, issued["instance"], issued["instance_id"],
                                  issued["epoch"], w.capability)
        self._reported, self._reported_at = None, float("-inf")  # новая эпоха — лимиты пусты
        self._stored_at = float("-inf")
        self._adopt_at = 0.0
        if self._board is not None and self._board.gated_for(self) and self._capacity is None:
            with suppress(BrokerRefused):  # без ёмкости места нет, и первая заявка вышла бы пустой
                self._seen(await self._broker.capacity(w.capability))
        return await self._hello()

    async def _hello(self, free: frozenset[str] | None = None) -> dict[str, Any]:
        w, h = self.worker, self._held()
        projects = self._claimed = await self._projects() if free is None else free
        self._claim_at = time.monotonic() + CLAIM_EVERY_S
        self._announced = self._hello_parallel()
        return await enrollment.office_hello(w.principal, h.instance, enrollment.HelloClaim(
            w.runtime, MACHINE, w.account_id, tuple(sorted(projects)), self._announced,
            profile=account_profile(w, self._account)))

    def _hello_parallel(self) -> int:
        """Диспетчер сверяет живые аренды с этим числом; в базе оно от 1 до 16. Ноль не
        объявляется: без места заявка и так пустая, оферов нет. Свой незакрытый прогон доводится и без места."""
        if self.worker.capability == "agent:opencode":
            return 1
        return max(1, min(HELLO_PARALLEL_MAX, self.parallel() + self._resumes()))

    async def _free(self) -> frozenset[str]:
        """Незанятые проекты, по которым бывают оферы: заявка вмещает не больше 32. На паузе,
        у выключенного профиля и без свободного слота — ни одного: диспетчер не тратит раунды и
        повторы карточки. О заявке, долго пустой не из-за своих прогонов и пауз, узнаёт владелец."""
        now = datetime.now(UTC)
        held = self._faults.held(now)
        if self._paused() or WHOLE in held or self._full():
            await self._empty.note(None, now)
            return frozenset()
        try:
            cap = self._seen(await self._broker.capacity(self.worker.capability))
        except BrokerRefused as exc:
            await self._empty.note(exc.code, now)
            if exc.code in CLOSED:
                return frozenset()
            raise
        if not cap.enabled:
            await self._empty.note("disabled", now)
            return frozenset()
        free = (cap.projects & executor_projects()) - held if cap.free > 0 else frozenset()
        await self._empty.note(None if free or held or self.runs else NO_ROOM, now)
        return free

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
        if free != self._claimed or self._hello_parallel() != self._announced:
            await self._hello(free)
        await self.sync_account()

    async def _adopt(self) -> None:
        """Прогоны остановленного цикла этого исполнителя: они идут у брокера (broker_adopt.py)."""
        if time.monotonic() < self._adopt_at:
            return
        self._adopt_at = time.monotonic() + CLAIM_EVERY_S
        await cancel_closed(self._held(), self._broker)
        for run in await adopt_left(self._held()):
            self.runs[(run.room, run.task_id)] = run
            self._claim_at = 0.0

    async def _answer(self, probe: dict[str, Any]) -> None:
        try:
            self._seen(await self._broker.capacity(self.worker.capability))
        except BrokerRefused as exc:
            log.warning("%s: broker capacity refused (%s), probe left to expire",
                        self.worker.principal, exc.code)
            return
        await probing.office_probe_result(self.worker.principal, self._held().instance,
                                          probe["probe_id"], probe["challenge"])
