"""Постановка прогона под принятой арендой: не больше одного прогона на карточку.

До постановки ищется прежний прогон карточки (авария, потеря аренды, неподтверждённая отмена).
Он ещё идёт, закончен с итогом или мог отправить ветку — новый не ставится, доводится этот.
Номер прежнего не записан — ставим с его же ключом: брокер вернёт тот же прогон."""
from __future__ import annotations

import asyncio
import logging

from vera_shared.db.engine import get_session
from vera_shared.inbox.policy import load_policy
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_guard import registered_repo
from vera_shared.office.executors.broker_journal import journal, read_rest
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused, BrokerRunRequest
from vera_shared.office.executors.broker_progress import outcome_of
from vera_shared.office.executors.broker_prompt import task_prompt
from vera_shared.office.executors.broker_public import publish_message
from vera_shared.office.executors.broker_repo import OfferedTask, Submission, open_submission
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_runs import release_run
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.task_errors import StaleLease, TaskNotFound

log = logging.getLogger(__name__)

#: прогон кончился ничем: можно ставить новый, если он не оставил ветку
DEAD = frozenset({"failed", "cancelled", "timed_out"})


async def _earlier(broker: BrokerJobs, run: ActiveRun, prior: Submission) -> ActiveRun | None:
    """Прежний прогон, который надо довести под новой арендой вместо постановки нового."""
    if prior.run_id is None:
        return None
    old = ActiveRun(run.room, run.task_id, run.fencing, prior.run_id, run.project_key, prior.key,
                    prior.repo, adopted=True)
    events, old.after_seq = await read_rest(broker, old.run_id, 0)
    for event in events:
        old.note(event)
    old.end(outcome_of(events))
    if old.outcome is not None and old.outcome.kind in DEAD and not old.may_have_branch:
        return None
    return old


async def _started(who: LeaseHolder, run: ActiveRun) -> None:
    try:
        await journal(who, run, "started")
    except Exception as exc:  # прогон уже идёт: без записи его найдёт прежний ключ
        log.warning("run %s not journalled: %s", run.run_id, type(exc).__name__)


async def submit_run(who: LeaseHolder, w: BrokerWorker, broker: BrokerJobs, task: OfferedTask,
                     fencing: int) -> tuple[str, ActiveRun | None]:
    """(исход, прогон); прогона нет — карточка уже освобождена или аренда потеряна."""
    project = project_key_or_none(task.project) or ""
    run = ActiveRun(task.room, task.task_id, fencing, 0, project,
                    f"office:{task.room}:{task.task_id}:{fencing}")
    again = False
    try:
        policy = await load_policy(task.project, w.principal)
        if not policy.allowed:
            await release_run(who, run, "open", "checkpoint: project or agent rules unavailable")
            return "policy_unavailable", None
        async with get_session() as s:
            prior = await open_submission(s, task.room, task.task_id)
        if prior is not None:
            try:
                old = await _earlier(broker, run, prior)
            except BrokerRefused as exc:
                await release_run(who, run, "open", "checkpoint: earlier broker run "
                                  f"{prior.run_id} not read ({exc.code}), no new run started",
                                  "busy")
                return "prior_unread", None
            if old is not None:
                await _started(who, old)
                return "adopted", old
            if prior.run_id is None:
                again, run.key = True, prior.key
        run.repo = await registered_repo(who, project)
        await journal(who, run, "submitting")
        run.run_id = await broker.submit(BrokerRunRequest(
            capability=w.capability, account_id=w.account_id, project_key=project,
            task_id=task.task_id, prompt=policy.prompt + "\n\n" + task_prompt(task),
            idempotency_key=run.key, model=w.model,
            publish_message=publish_message(task.task_id)))
    except (StaleLease, TaskNotFound):
        return "lost", None
    except BrokerRefused as exc:
        if exc.code == "unavailable":
            await release_run(who, run, "blocked",
                              "checkpoint: verify broker submission before retry")
        elif again and exc.code == "busy":  # 409 и при занятом проекте, и при прежнем прогоне
            await release_run(who, run, "blocked", "checkpoint: an earlier submission may have "
                              f"started a run, verify key {run.key} at the broker")
        else:
            await release_run(who, run, "open",
                              f"checkpoint: broker refused the run ({exc.code})", exc.code)
        return f"refused:{exc.code}", None
    except (Exception, asyncio.CancelledError):
        await release_run(who, run, "blocked",
                          "checkpoint: verify interrupted broker submission")
        raise
    await _started(who, run)
    return "accepted", run
