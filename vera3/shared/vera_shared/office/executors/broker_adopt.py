"""Что новый цикл исполнителя делает с прогонами прежнего: доводит идущие, отменяет ненужные.

Одна плохая строка или сбой на ней не мешает остальным: такт исполнителя идёт дальше."""
from __future__ import annotations

import logging

from vera_shared.office.executors.broker_lease import release_run
from vera_shared.office.executors.broker_port import BrokerJobs
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_run_store import (
    cancel_sent,
    closed_runs,
    erase_ended,
    left_runs,
    take_over,
)

log = logging.getLogger(__name__)


async def _give_back(who: LeaseHolder, run: ActiveRun) -> None:
    """Прогон мог идти, и в журнале он открыт: следующая постановка сначала сверит его, второго не будет."""
    name = f"run {run.run_id}" if run.run_id else f"submission {run.key}"
    await release_run(who, run, "open", (
        f"checkpoint: the stored record of broker {name} is not readable, so it could not be continued "
        "after a restart. The next broker executor checks this run first"), "busy")


async def adopt_left(who: LeaseHolder) -> list[ActiveRun]:
    """Прогоны остановленного цикла, чья аренда теперь у этого."""
    taken = []
    for key, previous in await left_runs(who.principal, who.instance_id):
        try:
            run = await take_over(who, key, previous)
            if run is not None and run.unreadable:
                await _give_back(who, run)
            elif run is not None:
                taken.append(run)
        except Exception as exc:
            log.warning("%s: run %s not taken over: %s", who.principal, key, type(exc).__name__)
    return taken


async def cancel_closed(who: LeaseHolder, broker: BrokerJobs) -> None:
    """Карточку закончили или отменили, пока её прогон никто не вёл: Брокер работал бы зря и мог
    отправить ветку. Отказ Брокера повторяется, пока прогон ещё может идти."""
    await erase_ended()
    for key, run_id in await closed_runs(who.principal):
        try:
            await broker.cancel(run_id)
            await cancel_sent(key)
        except Exception as exc:
            log.warning("%s: run %s of a closed card not cancelled: %s", who.principal, run_id,
                        type(exc).__name__)
