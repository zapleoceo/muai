"""Сверка неясного прогона с Брокером, пока карточка остаётся за исполнителем.

Ответ на постановку потерян, события не читаются или отмена не подтверждена: прогон может идти,
поэтому карточку нельзя ни ставить заново, ни отдать. Сверка повторяется сама. Дольше CHECK_MAX
ответа нет: постановка закрывается по сроку, карточка возвращается в очередь."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta

from vera_shared.office.executors.broker_continue_lost import without_session
from vera_shared.office.executors.broker_guard import handover_problem
from vera_shared.office.executors.broker_journal import journal
from vera_shared.office.executors.broker_lease import release_run
from vera_shared.office.executors.broker_marks import CHECKED, UNREAD_MAX_S
from vera_shared.office.executors.broker_model import unsafe_replay
from vera_shared.office.executors.broker_port import (
    MAX_CONFLICTS,
    BrokerJobs,
    BrokerRefused,
    BrokerRunRequest,
)
from vera_shared.office.executors.broker_run_state import (
    ActiveRun,
    LeaseHolder,
    ModelPick,
    with_publication,
)
from vera_shared.office.executors.broker_run_store import rework_of, save_check
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

#: за это время любой прогон кончился по своему сроку
CHECK_MAX = timedelta(seconds=UNREAD_MAX_S)
DELAYS = tuple(timedelta(seconds=s) for s in (5, 15, 30, 60))


def too_early(run: ActiveRun) -> bool:
    return run.next_check is not None and utc_naive_now() < run.next_check


async def unclear(who: LeaseHolder, run: ActiveRun, why: str) -> bool:
    """Сверка не удалась. True — срок вышел, карточка возвращена в очередь."""
    now = utc_naive_now()
    run.unclear_since = run.unclear_since or now
    if now - run.unclear_since >= CHECK_MAX:
        name = f"run {run.run_id}" if run.run_id else f"submission {run.key}"
        await journal(who, run, CHECKED)
        await release_run(who, run, "open", with_publication(run, "unclear", (
            f"checkpoint: the Broker did not confirm {name} for "
            f"{int(CHECK_MAX.total_seconds() // 60)} minutes ({why}); "
            "deadline expired, returned to the queue")), "host_fault")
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


async def submit_keyed(broker: BrokerJobs, run: ActiveRun, request: BrokerRunRequest) -> int:
    """Only an occupied key makes a different, older payload safe to replay.

    Always start with the authorised body, even after losing the reply or restarting.
    The broker must confirm the conflict again before each alternative.
    """
    current = replace(request, conflicts=[])
    try:
        ident = await broker.submit(current)
    except BrokerRefused as exc:
        if not exc.key_conflict or not request.conflicts:
            raise
    else:
        run.request = current
        return ident
    # At most two extra calls per check. Start with the original and the latest candidate.
    history = request.conflicts[:MAX_CONFLICTS]
    pairs = [history[0], *reversed(history[1:])]
    start = (run.checks * 2) % len(pairs)
    for previous in (pairs[start:] + pairs[:start])[:2]:
        old = BrokerRunRequest(**previous["request"])
        if old.idempotency_key != run.key or old.task_id != run.task_id:
            raise BrokerRefused("unavailable")
        try:
            ident = await broker.submit(old)
        except BrokerRefused as exc:
            if not exc.key_conflict:
                raise
            continue
        run.request, run.card, run.submitter = old, previous["card"], previous["principal"]
        run.pick = ModelPick(**previous["pick"]) if previous["pick"] else ModelPick(old.model or "")
        run.rework, run.catch_up = rework_of(previous["rework"]), True
        run.stale, run.retaken = previous["stale"], previous["stale"] == "card_taken"
        return ident
    raise BrokerRefused("busy", key_conflict=True)


async def locate(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun) -> bool:
    """Номер прогона неизвестен: тот же запрос с тем же ключом вернёт прежний прогон, а если
    постановка до брокера не дошла, поставит его."""
    if too_early(run):
        return False
    if run.request is None:
        return await unclear(who, run, "submit: request not stored")
    if run.request.checkpoint_target:
        if run.stale or run.retaken or run.submitter not in (None, who.principal):
            return await unclear(who, run, "checkpoint: assignment changed")
        if problem := await handover_problem(who, run):
            return await unclear(who, run, f"checkpoint: {problem}")
    if await unsafe_replay(run.room, run.task_id, run.request, run.card):
        # Do not close the key. A fresh admission checks the worker's grants and selects Astra.
        await release_run(who, run, "open", "checkpoint: повтор требует проверки Astra", "disabled")
        return True
    try:
        run.run_id = await submit_keyed(broker, run, run.request)
    except BrokerRefused as exc:
        if exc.code == "not_allowed" and run.request.conflicts:
            await release_run(who, run, "open", "checkpoint: broker denied the replacement", "disabled")
            return True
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
