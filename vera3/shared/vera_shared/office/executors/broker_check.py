"""Сверка неясного прогона с Брокером, пока карточка остаётся за исполнителем.

Ответ на постановку потерян, события не читаются или отмена не подтверждена: прогон может идти,
поэтому карточку нельзя ни ставить заново, ни отдать. Сверка повторяется сама. Дольше CHECK_MAX
ответа нет: карточка blocked с причиной."""
from __future__ import annotations

import logging
from datetime import timedelta

from vera_shared.office.executors.broker_continue_lost import without_session
from vera_shared.office.executors.broker_journal import journal
from vera_shared.office.executors.broker_lease import release_run
from vera_shared.office.executors.broker_marks import UNREAD_MAX_S
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_run_state import (
    CLOSE_HINT,
    ActiveRun,
    LeaseHolder,
    with_publication,
)
from vera_shared.office.executors.broker_run_store import save_check
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

#: за это время любой прогон кончился по своему сроку
CHECK_MAX = timedelta(seconds=UNREAD_MAX_S)
DELAYS = tuple(timedelta(seconds=s) for s in (5, 15, 30, 60))


def too_early(run: ActiveRun) -> bool:
    return run.next_check is not None and utc_naive_now() < run.next_check


async def unclear(who: LeaseHolder, run: ActiveRun, why: str) -> bool:
    """Сверка не удалась. True — срок вышел, карточка освобождена и ждёт человека."""
    now = utc_naive_now()
    run.unclear_since = run.unclear_since or now
    if now - run.unclear_since >= CHECK_MAX:
        name = f"run {run.run_id}" if run.run_id else f"submission {run.key}"
        await release_run(who, run, "blocked", with_publication(run, "unclear", (
            f"checkpoint: the Broker did not confirm {name} for "
            f"{int(CHECK_MAX.total_seconds() // 60)} minutes ({why}){CLOSE_HINT}")))
        return True
    if not too_early(run):
        run.next_check = now + DELAYS[min(run.checks, len(DELAYS) - 1)]
        run.checks += 1
        log.warning("%s: %s not clear yet (%s)", who.principal, run.run_id or run.key, why)
        await save_check(who, run, why)
    return False


async def answered(who: LeaseHolder, run: ActiveRun) -> None:
    if run.unclear_since is not None:
        run.checks, run.unclear_since, run.next_check = 0, None, None
        await save_check(who, run, None)


async def not_started(who: LeaseHolder, run: ActiveRun, code: str) -> None:
    """Брокер точно ничего не создал: карточка сразу возвращается в очередь."""
    await journal(who, run, "refused")
    await release_run(who, run, "open", f"checkpoint: broker refused the run ({code})", code)


async def locate(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun) -> bool:
    """Номер прогона неизвестен: тот же запрос с тем же ключом вернёт прежний прогон, а если
    постановка до брокера не дошла, поставит его."""
    if too_early(run):
        return False
    if run.request is None:
        return await unclear(who, run, "submit: request not stored")
    try:
        run.run_id = await broker.submit(run.request)
    except BrokerRefused as exc:
        if exc.no_run and run.resumed and exc.code != "busy":
            await without_session(who, run)
            return False
        if exc.no_run:
            await not_started(who, run, exc.code)
            return True
        return await unclear(who, run, f"submit: {exc.code}")
    await answered(who, run)
    run.catch_up = True
    await journal(who, run, "started")
    return False
