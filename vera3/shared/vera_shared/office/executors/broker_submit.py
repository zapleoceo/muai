"""Постановка прогона под принятой арендой: не больше одного прогона на карточку.

Прежний незакрытый прогон (авария, потеря аренды, неясная постановка) разбирается первым, до
правил проекта и до проверки рабочей папки. Он жив, закончен с итогом или мог отправить ветку —
доводится он. Карточку с тех пор брал другой держатель или её текст правили — прогон доводится до
конца, но его итог не принимается, и карточка возвращается в очередь. Номер не записан — ставим с
тем же ключом и тем же запросом: брокер вернёт тот же прогон. Неясность сверяет broker_check.py."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, replace

from vera_shared.inbox.policy import load_policy
from vera_shared.office.batch_quota import room_for_new_run
from vera_shared.office.batches import clean_path
from vera_shared.office.executors.broker_alerts import alert_stopped
from vera_shared.office.executors.broker_check import submit_keyed, unclear
from vera_shared.office.executors.broker_config import PROVIDERS, BrokerWorker
from vera_shared.office.executors.broker_continue import continue_previous
from vera_shared.office.executors.broker_continue_lost import without_session
from vera_shared.office.executors.broker_faults import (
    FAULT_LIMIT,
    SUBMIT_DENIED,
    card_faults,
    server_side,
    temporary_return,
)
from vera_shared.office.executors.broker_guard import registered_repo
from vera_shared.office.executors.broker_journal import journal, read_rest
from vera_shared.office.executors.broker_lease import lease_held, release_run
from vera_shared.office.executors.broker_model import (
    NOT_ALLOWED,
    AstraUnavailable,
    pick_codex,
    pick_model,
    unsafe_replay,
)
from vera_shared.office.executors.broker_port import (
    MAX_CONFLICTS,
    BrokerJobs,
    BrokerRefused,
    BrokerRunRequest,
)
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
    ActiveRun,
    LeaseHolder,
    ModelPick,
)
from vera_shared.office.pm_model_fit import is_architecture
from vera_shared.office.ports.executor import DeclineReason
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room.task_errors import StaleLease, TaskNotFound

log = logging.getLogger(__name__)

#: прогон кончился ничем: можно ставить новый, если он не оставил ветку
DEAD = frozenset({"failed", "cancelled", "timed_out"})
Result = tuple[str, ActiveRun | None]
#: карточка, проект, это повтор прежней постановки → причина не ставить
Recheck = Callable[[OfferedTask, str, bool], Awaitable[DeclineReason | None]]


def _stale(prior: Submission) -> str | None:
    return "card_taken" if prior.retaken else "card_changed" if prior.changed else None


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


async def _settle_earlier(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                          prior: Submission) -> Result | None:
    """Итог разбора прогона с известным номером; None — он кончился ничем, можно ставить новый.
    События не читаются — прогон берётся как есть: сверку повторяет каждый такт."""
    old = replace(run, run_id=prior.run_id or 0, key=prior.key, repo=prior.repo, adopted=True,
                  card=prior.card, usage={}, bounds={}, submitter=prior.principal,
                  rework=prior.rework, pick=prior.pick, request=prior.request,
                  stale=_stale(prior), catch_up=True)
    try:
        events, old.after_seq = await read_rest(broker, old.run_id, 0)
    except BrokerRefused as exc:
        await _started(who, old)
        await unclear(who, old, f"events: {exc.code}")
        return "adopted", old
    old.catch_up = False
    for event in events:
        old.note(event)
    old.end(outcome_of(events))
    if old.outcome is not None and old.outcome.kind in DEAD and not old.may_have_branch:
        if server_side(old.outcome, old.project_key):
            return "adopted", old  # первый же такт вернёт карточку, учтёт сбой и начнёт паузу
        await journal(who, old, "settled")
        return None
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
    """Прогон мог начаться: карточка остаётся за исполнителем, и он сверяет её с Брокером."""
    if exc.code == "not_allowed" and run.request and run.request.conflicts:
        await release_run(who, run, "open", "checkpoint: broker denied the replacement", "disabled")
        return "no_room", None
    if not exc.no_run and (again or exc.code == "unavailable"):
        await unclear(who, run, f"submit: {exc.code}{_of_another(who, run.submitter)}")
        return f"refused:{exc.code}", run
    await _journal_quietly(who, run, "refused")
    note = f"checkpoint: broker refused the run ({exc.code})"
    if exc.code == "not_allowed":
        await _denied(who, run, note)
    else:
        await release_run(who, run, "open", note, exc.code)
    return f"refused:{exc.code}", None


async def _lost(who: LeaseHolder, run: ActiveRun, exc: Exception, placed: bool) -> None:
    """Прогон не поставлен. Аренда ещё наша — карточка возвращается с причиной, а не молчит до её конца."""
    log.warning("%s: no broker run for %s: %s", who.principal, run.task_id, exc)
    if not placed and await lease_held(who, run):
        with suppress(StaleLease, TaskNotFound):
            await release_run(who, run, "open", f"checkpoint: broker run not placed: {exc}", "busy")


async def _no_room(who: LeaseHolder, run: ActiveRun, prior: Submission | None,
                   why: DeclineReason) -> Result:
    note = f"checkpoint: no room for a new broker run on this server or subscription ({why})"
    if prior is not None:
        note += f"; the next attempt checks broker key {run.key} first"
    await release_run(who, run, "open", note, why)
    return "no_room", None


def _replacement(req: BrokerRunRequest, prior: Submission) -> BrokerRunRequest:
    """Store the new body first. The older bodies are for confirmed conflicts only."""
    old = prior.request
    if old is None:
        return req
    stale = _stale(prior)
    entry = {"request": asdict(replace(old, conflicts=[])), "card": prior.card, "stale": stale,
             "principal": prior.principal, "pick": asdict(prior.pick) if prior.pick else None,
             "rework": asdict(prior.rework) if prior.rework else None}
    body = asdict(req)
    previous = [item for item in old.conflicts if item["request"] != body]
    if stale:
        previous = [{**item, "stale": stale} for item in previous]
    if old != req:
        previous.append(entry)
    if len(previous) > MAX_CONFLICTS:
        previous = previous[:1] + previous[-(MAX_CONFLICTS - 1):]
    return replace(req, conflicts=previous)


async def _place(who: LeaseHolder, w: BrokerWorker, broker: BrokerJobs, run: ActiveRun,
                 req: BrokerRunRequest, allow_fallback: bool) -> int:
    """Резерв после 403 допустим только для новой постановки без обязательной модели."""
    try:
        return await submit_keyed(broker, run, req)
    except BrokerRefused as exc:
        if exc.no_run and run.resumed and exc.code != "busy":
            await without_session(who, run)
            return await _place(who, w, broker, run, replace(req, session_id=None), allow_fallback)
        if not allow_fallback or exc.code != "not_allowed" or run.pick is None or req.model == w.model:
            raise
    run.pick = replace(run.pick, launched=w.model, why=NOT_ALLOWED)
    run.request = replace(req, model=w.model)
    await journal(who, run, "submitting")
    return await broker.submit(run.request)


def _reserved_paths(paths: list[str] | None) -> list[str] | None:
    """Ambiguous paths stay exclusive at the broker."""
    reserved: set[str] = set()
    for raw in paths or ():
        if not isinstance(raw, str):
            return None
        relative = raw.strip().replace("\\", "/").rstrip("/")
        if (not relative or relative.startswith("/") or ":" in relative
                or any(ord(char) < 32 or ord(char) == 127 for char in relative)
                or any(part == ".." for part in relative.split("/"))):
            return None
        path = clean_path(relative)
        if not path or len(path) > 512 or any(char in path for char in "?[]"):
            return None
        reserved.add(path)
    return sorted(reserved) if 0 < len(reserved) <= 64 else None


async def submit_run(who: LeaseHolder, w: BrokerWorker, broker: BrokerJobs, task: OfferedTask,
                     fencing: int, prior: Submission | None = None, *,
                     may_start: bool = True, recheck: Recheck | None = None,
                     path_reservations: bool = False) -> Result:
    """(исход, прогон); прогона нет — карточка уже освобождена или аренда потеряна.
    may_start=False — места новому прогону нет (broker_scale): прежний ещё можно довести.
    recheck — последняя проверка перед постановкой: причина её не делать или None."""
    project = access_key_or_none(task.project) or ""
    run = ActiveRun(task.room, task.task_id, fencing, 0, project,
                    f"office:{task.room}:{task.task_id}:{fencing}", card=card_of(task),
                    provider=PROVIDERS.get(who.capability))
    placed = False  # след постановки записан: прогон мог начаться
    try:
        if prior is not None and prior.run_id is not None:
            if (result := await _settle_earlier(who, broker, run, prior)) is not None:
                return result
            prior = None
            if may_start and not await room_for_new_run(who.instance_id, (task.room, task.task_id)):
                return await _no_room(who, run, None, "quota")
        if prior is not None:
            run.key, run.adopted, run.retaken = prior.key, True, prior.retaken
            run.submitter, run.request = prior.principal, prior.request
            run.card, run.stale = prior.card, _stale(prior) if prior.request else None
            if prior.card and _stale(prior) is None:
                run.card = {name: prior.card.get(name) for name in CARD_FIELDS}
                task = replace(task, **run.card, rework=prior.rework)
        if not may_start:
            return await _no_room(who, run, prior, "busy")
        policy = await load_policy(task.project, w.principal)
        if not policy.allowed:
            await release_run(who, run, "open", "checkpoint: project or agent rules unavailable",
                              "disabled" if prior else None)
            return "policy_unavailable", None
        run.repo = await registered_repo(who, project)
        # Только сохранённое тело можно повторить с прежней моделью. В старых записях
        # может остаться один ключ и выбор модели без запроса. Тогда выбор делаем заново.
        own = (prior is not None and prior.request is not None and prior.principal == w.principal
               and (prior.request.account_id, prior.request.capability) == (w.account_id, w.capability))
        if own and prior and prior.request and not _stale(prior):
            own = not await unsafe_replay(task.room, task.task_id, prior.request, card_of(task))
        strict = False
        if (not own or (prior and _stale(prior))) and w.capability == "agent:codex":
            architecture = is_architecture(task.title, task.note) or is_architecture(None, task.next_action)
            try:
                run.pick, strict = await pick_codex(w, broker, task.room, task.task_id, architecture)
            except AstraUnavailable as exc:
                scope = "архитектуры" if architecture else "сложной задачи"
                note = f"checkpoint: для {scope} нужна Astra, {exc}"
                await release_run(who, run, "open", note, "disabled")
                return "no_room", None
        else:
            run.pick = (prior.pick or ModelPick(prior.request.model or w.model) if own
                        else await pick_model(w, broker, task.room, task.task_id))
        if recheck is not None and (
                why := await recheck(task, project, prior is not None)) is not None:
            return await _no_room(who, run, prior, why)
        if prior is None and task.rework is not None:  # повтор идёт с той же веткой, что и постановка
            task = replace(task, rework=await continue_previous(project, task.task_id, task.rework))
        run.rework = task.rework
        parts = (policy.prompt, RETAKEN if run.retaken else "", task_prompt(task))
        req = BrokerRunRequest(
            capability=w.capability, account_id=w.account_id, project_key=project,
            task_id=task.task_id, prompt="\n\n".join(p for p in parts if p),
            idempotency_key=run.key, model=run.pick.launched,
            publish_message=publish_message(task.task_id),
            base_branch=run.rework.branch if run.rework else None,
            base_sha=run.rework.sha if run.rework else None,
            executor_paths=_reserved_paths(task.paths) if path_reservations else None,
            session_id=run.rework.session if run.rework and run.rework.author == w.principal else None)
        if prior is not None and (not own or _stale(prior)):
            run.request = _replacement(req, prior)
            run.card, run.submitter, run.retaken, run.stale = card_of(task), None, False, None
        else:
            run.request = (prior and prior.request) or req
        await journal(who, run, "submitting")
        placed = True
        run.run_id = await _place(who, w, broker, run, run.request, allow_fallback=prior is None and not strict)
    except (StaleLease, TaskNotFound) as exc:
        await _lost(who, run, exc, placed)
        return "lost", None
    except BrokerRefused as exc:
        return await _refused(who, run, exc, again=prior is not None)
    except Exception as exc:
        if not placed:
            await release_run(who, run, "open", "checkpoint: broker run not placed, "
                              f"{type(exc).__name__}", "busy")
            raise
        await unclear(who, run, f"submit: {type(exc).__name__}")
        return "unclear", run
    except asyncio.CancelledError:
        if not placed:  # запись о постановке есть — карточку подхватит следующий цикл
            await release_run(who, run, "open", "checkpoint: stopped before the submission", "busy")
        raise
    run.retaken = run.retaken and run.stale is not None
    await _started(who, run)
    return "accepted", run
