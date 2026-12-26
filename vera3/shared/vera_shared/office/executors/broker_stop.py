"""Исполнителя убрали из настройки: отмена его прогонов, дочитывание их конца, освобождение карточек.
При выкладке и смене настроек прогоны не трогаются: их подхватит новый цикл (broker_run_store.py).

Каждый шаг ограничен по времени: вместе с записью в базу он обязан уложиться в
`stop_grace_period` сервиса bot-telegram, иначе Docker убьёт процесс до освобождения."""
from __future__ import annotations

import asyncio
import logging

from vera_shared.office.executors.broker_journal import await_ends
from vera_shared.office.executors.broker_port import BrokerJobs
from vera_shared.office.executors.broker_run_state import (
    ActiveRun,
    LeaseHolder,
    with_publication,
)
from vera_shared.office.executors.broker_runs import release_run, release_settled
from vera_shared.room.task_errors import StaleLease

log = logging.getLogger(__name__)

STOP_CANCEL_S = 10.0
#: сколько при остановке ждать конца отменённых прогонов
STOP_WAIT_S = 5.0
#: запас на последний запрос событий сверх STOP_WAIT_S
STOP_READ_S = 10.0


async def _cancel(broker: BrokerJobs, run: ActiveRun) -> None:
    run.stop_asked = True
    try:
        await asyncio.wait_for(broker.cancel(run.run_id), STOP_CANCEL_S)
        run.cancelled = True
    except Exception as exc:
        log.warning("cancel of run %s: %s", run.run_id, type(exc).__name__)


async def _release(h: LeaseHolder, run: ActiveRun) -> None:
    if run.outcome is not None and not run.active:
        await release_settled(h, run, run.outcome)
        return
    unsure = "cancelled, its end was not seen" if run.cancelled else "cancellation not confirmed"
    note = (f"checkpoint: broker run {run.run_id or run.key}, seq {run.after_seq}, {unsure}: "
            "the next broker executor checks it first")
    await release_run(h, run, "open", with_publication(run, "cancelled", note), "busy")


async def stop_runs(h: LeaseHolder, broker: BrokerJobs, runs: list[ActiveRun]) -> None:
    """Конец прогона не виден — его след открыт, и новый прогон без сверки не поставить."""
    going = [run for run in runs if run.active and run.run_id]
    await asyncio.gather(*(_cancel(broker, run) for run in going))
    try:
        await asyncio.wait_for(await_ends(broker, going, STOP_WAIT_S), STOP_WAIT_S + STOP_READ_S)
    except TimeoutError:
        log.warning("%s: last events not read in time", h.principal)
    for run in runs:
        try:
            await _release(h, run)
        except StaleLease:
            log.warning("%s: lease of %s already lost", h.principal, run.task_id)
        except Exception as exc:  # still release the remaining runs
            log.warning("%s: release failed (%s)", h.principal, type(exc).__name__)
