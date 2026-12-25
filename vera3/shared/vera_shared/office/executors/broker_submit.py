"""Постановка прогона под принятой арендой: не больше одного прогона на карточку.

Прежний незакрытый прогон (авария, потеря аренды, неясная постановка) разбирается первым, до
правил проекта и до проверки рабочей папки. Он жив, закончен с итогом или мог отправить ветку —
доводится он. Карточку с тех пор брал другой держатель или её текст правили — прогон не
принимается, карточка blocked с его номером и веткой. Номер не записан — ставим с тем же ключом
и тем же текстом: брокер вернёт тот же прогон. Пока прежний прогон может идти, карточка
освобождается только в blocked."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace

from vera_shared.inbox.policy import load_policy
from vera_shared.office.batch_quota import room_for_new_run
from vera_shared.office.executors.broker_alerts import alert_stopped
from vera_shared.office.executors.broker_config import PROVIDERS, BrokerWorker
from vera_shared.office.executors.broker_continue import continue_previous
from vera_shared.office.executors.broker_faults import (
    FAULT_LIMIT,
    SUBMIT_DENIED,
    card_faults,
    server_side,
    temporary_return,
)
from vera_shared.office.executors.broker_guard import registered_repo
from vera_shared.office.executors.broker_journal import journal, read_rest
from vera_shared.office.executors.broker_model import NOT_ALLOWED, pick_model
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused, BrokerRunRequest
from vera_shared.office.executors.broker_pr import PullRequest
from vera_shared.office.executors.broker_progress import RunOutcome, outcome_of
from vera_shared.office.executors.broker_prompt import RETAKEN, task_prompt
from vera_shared.office.executors.broker_public import publish_message
from vera_shared.office.executors.broker_repo import (
    CARD_FIELDS,
    OfferedTask,
    Submission,
    card_of,
)
from vera_shared.office.executors.broker_run_state import (
    CLOSE_HINT,
    ActiveRun,
    LeaseHolder,
    ModelPick,
    with_publication,
)
from vera_shared.office.executors.broker_runs import release_run
from vera_shared.office.ports.executor import DeclineReason
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.task_errors import StaleLease, TaskNotFound

log = logging.getLogger(__name__)

#: прогон кончился ничем: можно ставить новый, если он не оставил ветку
DEAD = frozenset({"failed", "cancelled", "timed_out"})
Result = tuple[str, ActiveRun | None]
#: карточка, проект, это повтор прежней постановки → причина не ставить
Recheck = Callable[[OfferedTask, str, bool], Awaitable[DeclineReason | None]]


def _of_another(who: LeaseHolder, submitter: str | None) -> str:
    """Диспетчер первым предлагает карточку тому, кто ставил прогон: раз она здесь, его не было."""
    if submitter is None or submitter == who.principal:
        return ""
    return f"; submitted by {submitter}, which was not available"


async def _journal_quietly(who: LeaseHolder, run: ActiveRun, state: str) -> None:
    """Без записи постановка остаётся открытой, и прогон найдёт прежний ключ."""
    try:
        await journal(who, run, state)  # type: ignore[arg-type]
    except Exception as exc:
        log.warning("run %s: %s not journalled: %s", run.run_id, state, type(exc).__name__)


async def _started(who: LeaseHolder, run: ActiveRun) -> None:
    await _journal_quietly(who, run, "started")


async def _refuse_stale(who: LeaseHolder, old: ActiveRun, retaken: bool) -> Result:
    """Законченный прогон закрывается: карточку, возвращённую человеком, можно ставить заново.
    Живой остаётся открытым, пока не кончится."""
    ended = old.outcome is not None and not old.active
    if ended:
        await journal(who, old, "settled")
    old.pr = PullRequest(None, "card_taken" if retaken else "card_changed")
    kind = old.outcome.kind if old.outcome is not None else "running"
    then = "" if ended else "; wait for its end before reopening the card"
    await release_run(who, old, "blocked", with_publication(
        old, kind, f"checkpoint: earlier broker run {old.run_id} ({kind}) not adopted: the card "
                   f"was {'taken by another holder' if retaken else 'changed'} since, "
                   f"no new run started{then}"))
    return "prior_stale", None


async def _settle_earlier(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                          prior: Submission) -> Result | None:
    """Итог разбора прогона с известным номером; None — он кончился ничем, можно ставить новый."""
    old = replace(run, run_id=prior.run_id or 0, key=prior.key, repo=prior.repo, adopted=True,
                  card=prior.card, usage={}, bounds={}, submitter=prior.principal,
                  rework=prior.rework)
    try:
        events, old.after_seq = await read_rest(broker, old.run_id, 0)
    except BrokerRefused as exc:
        await release_run(who, run, "blocked", f"checkpoint: earlier broker run {prior.run_id} "
                          f"not read ({exc.code}), no new run started"
                          f"{_of_another(who, prior.principal)}{CLOSE_HINT}")
        return "prior_unread", None
    for event in events:
        old.note(event)
    old.end(outcome_of(events))
    if old.outcome is not None and old.outcome.kind in DEAD and not old.may_have_branch:
        if server_side(old.outcome, old.project_key):
            return "adopted", old  # первый же такт вернёт карточку, учтёт сбой и начнёт паузу
        await journal(who, old, "settled")
        return None
    if prior.changed or prior.retaken:
        return await _refuse_stale(who, old, prior.retaken)
    await _started(who, old)
    return "adopted", old


async def _denied(who: LeaseHolder, run: ActiveRun, note: str) -> None:
    """403 — о ключе или модели, а не о карточке: она возвращается как после сбоя сервера и
    останавливается на том же пределе."""
    outcome = RunOutcome("failed", "", error_class=SUBMIT_DENIED)
    faults = await card_faults(run, outcome)
    temporary, why = temporary_return(run, outcome, faults)
    stopped = faults >= FAULT_LIMIT
    await release_run(who, run, "blocked" if stopped else "open", note + why, temporary)
    if stopped:
        await alert_stopped(who, run, SUBMIT_DENIED, faults)


async def _refused(who: LeaseHolder, run: ActiveRun, exc: BrokerRefused, again: bool) -> Result:
    if again:  # с прежним ключом любой отказ неоднозначен: 409 бывает и при живом прогоне
        await release_run(who, run, "blocked", "checkpoint: an earlier submission may have started "
                          f"a run ({exc.code}), verify key {run.key} at the broker"
                          f"{_of_another(who, run.submitter)}{CLOSE_HINT}")
    elif exc.code == "unavailable":
        await release_run(who, run, "blocked", "checkpoint: verify broker submission before "
                          f"retry, key {run.key}{CLOSE_HINT}")
    else:
        await _journal_quietly(who, run, "refused")
        note = f"checkpoint: broker refused the run ({exc.code})"
        if exc.code == "not_allowed":
            await _denied(who, run, note)
        else:
            await release_run(who, run, "open", note, exc.code)
    return f"refused:{exc.code}", None


async def _no_room(who: LeaseHolder, run: ActiveRun, prior: Submission | None,
                   why: DeclineReason) -> Result:
    note = f"checkpoint: no room for a new broker run on this server or subscription ({why})"
    if prior is not None:
        await release_run(who, run, "blocked", f"{note}, verify broker key {run.key}{CLOSE_HINT}")
    else:
        await release_run(who, run, "open", note, why)
    return "no_room", None


async def _place(who: LeaseHolder, w: BrokerWorker, broker: BrokerJobs, run: ActiveRun,
                 req: BrokerRunRequest, again: bool) -> int:
    """403 на выбор PM — не отказ карточке: прогона нет, ставим с моделью исполнителя."""
    try:
        return await broker.submit(req)
    except BrokerRefused as exc:
        if again or exc.code != "not_allowed" or run.pick is None or req.model == w.model:
            raise
    run.pick = replace(run.pick, launched=w.model, why=NOT_ALLOWED)
    await journal(who, run, "submitting")
    return await broker.submit(replace(req, model=w.model))


async def submit_run(who: LeaseHolder, w: BrokerWorker, broker: BrokerJobs, task: OfferedTask,
                     fencing: int, prior: Submission | None = None, *,
                     may_start: bool = True, recheck: Recheck | None = None) -> Result:
    """(исход, прогон); прогона нет — карточка уже освобождена или аренда потеряна.
    may_start=False — места новому прогону нет (broker_scale): прежний ещё можно довести.
    recheck — последняя проверка перед постановкой: причина её не делать или None."""
    project = project_key_or_none(task.project) or ""
    run = ActiveRun(task.room, task.task_id, fencing, 0, project,
                    f"office:{task.room}:{task.task_id}:{fencing}", card=card_of(task),
                    provider=PROVIDERS.get(who.capability))
    placed = False  # след постановки записан: закрыть её может владелец
    try:
        if prior is not None and prior.run_id is not None:
            if (result := await _settle_earlier(who, broker, run, prior)) is not None:
                return result
            prior = None
            if may_start and not await room_for_new_run(who.instance_id, (task.room, task.task_id)):
                return await _no_room(who, run, None, "quota")
        if prior is not None:
            run.key, run.adopted, run.retaken = prior.key, True, prior.retaken
            run.submitter, placed = prior.principal, True
            if prior.card and not prior.changed and not prior.retaken:
                run.card = {name: prior.card.get(name) for name in CARD_FIELDS}
                task = replace(task, **run.card, rework=prior.rework)
        if not may_start:
            return await _no_room(who, run, prior, "busy")
        policy = await load_policy(task.project, w.principal)
        if not policy.allowed:
            await release_run(who, run, "blocked" if prior else "open", "checkpoint: project or "
                              "agent rules unavailable" + (
                                  f", verify broker key {run.key}{CLOSE_HINT}" if prior else ""))
            return "policy_unavailable", None
        run.repo = await registered_repo(who, project)
        # свой повтор идёт с прежней моделью: другой запрос с тем же ключом брокер отвергнет.
        # Модель другого исполнителя может быть чужой подписки, поэтому после него выбор новый
        own = prior is not None and prior.principal == w.principal
        run.pick = (prior.pick or ModelPick(w.model) if own
                    else await pick_model(w, broker, task.room, task.task_id))
        if recheck is not None and (
                why := await recheck(task, project, prior is not None)) is not None:
            return await _no_room(who, run, prior, why)
        if prior is None and task.rework is not None:  # повтор идёт с той же веткой, что и постановка
            task = replace(task, rework=await continue_previous(project, task.task_id, task.rework))
        run.rework = task.rework
        await journal(who, run, "submitting")
        placed = True
        parts = (policy.prompt, RETAKEN if run.retaken else "", task_prompt(task))
        run.run_id = await _place(who, w, broker, run, BrokerRunRequest(
            capability=w.capability, account_id=w.account_id, project_key=project,
            task_id=task.task_id, prompt="\n\n".join(p for p in parts if p),
            idempotency_key=run.key, model=run.pick.launched,
            publish_message=publish_message(task.task_id),
            base_branch=run.rework.branch if run.rework else None,
            base_sha=run.rework.sha if run.rework else None), again=own)
    except (StaleLease, TaskNotFound):
        return "lost", None
    except BrokerRefused as exc:
        return await _refused(who, run, exc, again=prior is not None)
    except (Exception, asyncio.CancelledError):
        await release_run(who, run, "blocked", "checkpoint: verify interrupted broker submission "
                          f"{run.key}{CLOSE_HINT if placed else ''}")
        raise
    run.retaken = False
    await _started(who, run)
    return "accepted", run
