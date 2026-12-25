"""Прогон брокера под арендой задачи: события → room_task_progress с fencing экземпляра,
продление аренды, завершение fenced release с чекпоинтом.

Все записи в задачу идут через held_row (principal, instance, epoch, fencing): потерянная
аренда даёт StaleLease, и тогда прогон брокера отменяется, а в задачу ничего не пишется.
Тихий прогон без событий ничего не пишет, поэтому аренда сверяется тем же held_row на
каждом шаге до чтения событий: иначе он работал бы рядом с новым держателем.

Итог прогона хранится в ActiveRun до удачного release: сбой после терминала повторяет
завершение с тем же итогом, а не превращает готовую работу в повторный прогон."""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from vera_shared.db.engine import get_session
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.office.dispatch import retry_repo
from vera_shared.office.executors.broker_alerts import alert_quota_cycle, alert_stopped
from vera_shared.office.executors.broker_branch import look_up_branch
from vera_shared.office.executors.broker_evidence import WorkspaceEvidenceSink, evidence_from
from vera_shared.office.executors.broker_faults import (
    FAULT_LIMIT,
    QUOTA_ALERT_LIMIT,
    card_faults,
    temporary_return,
)
from vera_shared.office.executors.broker_guard import handover_problem
from vera_shared.office.executors.broker_instructions import UNCHECKED
from vera_shared.office.executors.broker_journal import journal
from vera_shared.office.executors.broker_marks import UNREAD_MAX_S
from vera_shared.office.executors.broker_port import BrokerEvent, BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_pr import PullRequest, open_pull_request
from vera_shared.office.executors.broker_progress import (
    QUOTA_EXHAUSTED,
    UNCONFIRMED,
    RunOutcome,
    full_sha,
    outcome_of,
    progress_text,
)
from vera_shared.office.executors.broker_release import release_target, request_release
from vera_shared.office.executors.broker_returns import record_return
from vera_shared.office.executors.broker_run_state import (
    CLOSE_HINT,
    ActiveRun,
    LeaseHolder,
    settled,
    with_publication,
)
from vera_shared.room import task_lifecycle, task_progress
from vera_shared.room.owner_block import OwnerBlock
from vera_shared.room.task_errors import StaleLease, TaskBusy, TaskNotFound
from vera_shared.room.task_lease import held_row
from vera_shared.voice_help.attest_state import is_attested

log = logging.getLogger(__name__)

LEASE_S = 900
EXTEND_EVERY_S = LEASE_S / 3


async def report(who: LeaseHolder, run: ActiveRun, text: str) -> None:
    await task_progress.progress(room=run.room, task_id=run.task_id, agent=who.principal,
                                 fencing_token=run.fencing, result=text, instance=who.instance)


async def _mark_temporary(who: LeaseHolder, run: ActiveRun, code: str) -> None:
    """До release: проход диспетчера сразу после него уже видит причину возврата."""
    try:
        async with get_session() as s:
            if not await retry_repo.mark_returned(s, run.room, run.task_id, who.instance_id,
                                                  run.fencing, code):
                await record_return(s, run.room, run.task_id, who.principal, run.fencing, code)
            await s.commit()
    except Exception as exc:  # без пометки возврат постоянный, но аренду отпустить надо
        log.warning("return of %s not marked: %s", run.task_id, type(exc).__name__)


async def release_run(who: LeaseHolder, run: ActiveRun, status: str, note: str,
                      temporary: str | None = None) -> None:
    """temporary — код временной причины (retry_repo.TEMPORARY): карточку предложат снова."""
    if temporary in retry_repo.TEMPORARY:
        await _mark_temporary(who, run, temporary)

    async def release(as_status: str) -> None:
        await task_lifecycle.release(room=run.room, task_id=run.task_id, agent=who.principal,
                                     fencing_token=run.fencing, status=as_status, note=note,
                                     instance=who.instance)
    try:
        await release(status)
    except OwnerBlock:  # карточка ждёт владельца: open запрещён, и повтор ничего не изменит
        await release("blocked")
    except TaskBusy:  # заверенная карточка: можно только open, автоподбор её не выдаёт
        await release("open")


async def lease_held(who: LeaseHolder, run: ActiveRun) -> bool:
    try:
        async with get_session() as s:
            await held_row(s, run.room, run.task_id, who.principal, run.fencing, who.instance,
                           renew=False)  # a silent broker must lose the card, the check may not prolong it
    except (StaleLease, TaskNotFound):
        return False
    return True


async def _cancel_quietly(broker: BrokerJobs, run_id: int) -> None:
    try:
        await broker.cancel(run_id)
    except BrokerRefused as exc:
        log.warning("broker run %s cancel refused: %s", run_id, exc.code)


async def _drop(broker: BrokerJobs, run: ActiveRun) -> None:
    """Аренда чужая: в карточку писать нельзя, известная ветка остаётся только в журнале."""
    log.warning("lease of %s/%s lost; dropping broker run %s, branch %s", run.room, run.task_id,
                run.run_id, (run.publication or {}).get("branch") if run.may_have_branch else None)
    if run.active:
        await _cancel_quietly(broker, run.run_id)


async def _confirm_branch(run: ActiveRun) -> None:
    pub = run.publication
    if run.branch_state is not None or not pub or pub.get("error_class") != UNCONFIRMED:
        return
    try:
        run.branch_state = await look_up_branch(pub)
    except Exception as exc:
        log.warning("branch of broker run %s: %s", run.run_id, type(exc).__name__)
        run.branch_state = "unknown"


async def _hand_over(who: LeaseHolder, run: ActiveRun, published: dict) -> None:
    """PR и получатель выпуска. Сделанное помнит прогон: повтор release их не повторяет."""
    if run.pr is None and (problem := await handover_problem(who, run)) is not None:
        run.pr = PullRequest(None, problem, UNCHECKED)
    if run.pr is None:
        try:
            run.pr = await open_pull_request(published, run.base_branch, run.task_id,
                                             run.rework.replaces if run.rework else None)
        except Exception as exc:  # отмена (CancelledError) проходит дальше
            log.warning("PR of broker run %s: %s", run.run_id, type(exc).__name__)
            run.pr = PullRequest(None, "internal_error", UNCHECKED)
    if run.pr.url and run.release_request is None:
        run.release_to, run.release_request = await release_target(run.project_key)


async def release_settled(who: LeaseHolder, run: ActiveRun, outcome: RunOutcome) -> None:
    """Освобождает карточку с итогом и только потом просит о выпуске: раньше её не взять."""
    status, note = settled(run, outcome)
    temporary: str | None = None
    faults, stopped, why = 0, False, ""
    if status == "open":
        faults = await card_faults(run, outcome)
        temporary, why = temporary_return(run, outcome, faults)
        stopped = not outcome.out_of_quota and faults >= FAULT_LIMIT
    await journal(who, run, "settled")
    await release_run(who, run, "blocked" if stopped else status, note[:4000 - len(why)] + why,
                      temporary)
    if outcome.out_of_quota and faults >= QUOTA_ALERT_LIMIT:
        await alert_quota_cycle(who, run, faults)
    if stopped:
        await alert_stopped(who, run, outcome.error_class or QUOTA_EXHAUSTED, faults)
    if run.release_to is not None and run.pr is not None and run.pr.url:
        await request_release(owner=run.release_to, sender=who.principal, room=run.room,
                              task_id=run.task_id, run_id=run.run_id, pr_url=run.pr.url,
                              sha=full_sha(run.publication or {}), notice=run.pr.notice)


async def _finish(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                  outcome: RunOutcome) -> None:
    if run.active:
        try:
            await broker.cancel(run.run_id)
        except Exception:
            await release_run(who, run, "blocked", with_publication(
                run, outcome.kind,
                f"checkpoint: verify cancellation of broker run {run.run_id}{CLOSE_HINT}"))
            return
        run.cancelled = True
    await _confirm_branch(run)
    pub = run.publication
    unpublished = bool(pub and pub.get("error_class"))
    if run.room == "main":
        await save_receipt("office-run", run.run_id,
                           {**run.usage, "provider": run.provider, "cache_in_input": True,
                            "latency_ms": round((time.monotonic() - run.started) * 1000)},
                           agent=who.principal, task_id=run.task_id,
                           note={"input_min": 1} if run.usage.get("input_min") else None,
                           success=outcome.kind == "completed" and not unpublished)
    # отправленная ветка идёт на ревью и после worker_lost или отмены: работа в ней сделана
    if outcome.kind != "mismatch" and not unpublished and pub and pub.get("branch"):
        await _hand_over(who, run, pub)
    await release_settled(who, run, outcome)


async def _observe(who: LeaseHolder, run: ActiveRun, events: tuple[BrokerEvent, ...],
                   evidence: WorkspaceEvidenceSink) -> None:
    now = datetime.now(UTC)
    for event in events:
        run.note(event)
        seen = evidence_from(event, principal=who.principal, instance_id=who.instance_id,
                             epoch=who.epoch, capability=who.capability, run_id=run.run_id,
                             now=now)
        if seen is None:
            continue
        try:
            await evidence.observed(seen)
        except Exception as exc:  # справка: из-за неё итог прогона не теряем
            log.warning("evidence of run %s: %s", run.run_id, type(exc).__name__)


async def _report_quietly(who: LeaseHolder, run: ActiveRun,
                          events: tuple[BrokerEvent, ...]) -> None:
    """Сбой строки отчёта не мешает продлить аренду и довести итог до карточки."""
    if (text := progress_text(events)) is None:
        return
    try:
        await report(who, run, text)
    except StaleLease:
        raise
    except Exception as exc:
        log.warning("report of run %s not written: %s", run.run_id, type(exc).__name__)


async def _extend(who: LeaseHolder, run: ActiveRun) -> None:
    now = time.monotonic()
    if now - run.extended_at < EXTEND_EVERY_S:
        return
    if run.outcome is None and now - run.read_at >= UNREAD_MAX_S:
        return
    await task_lifecycle.update(room=run.room, task_id=run.task_id, agent=who.principal,
                                fencing_token=run.fencing, extend_seconds=LEASE_S,
                                instance=who.instance)
    run.extended_at = now


async def pump_run(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                   evidence: WorkspaceEvidenceSink) -> bool:
    """Один шаг прогона; True — прогон для Офиса закончен (аренда отпущена или потеряна)."""
    if not await lease_held(who, run):
        await _drop(broker, run)
        return True
    # Такой карточке офер не выдаётся; проверка — чтобы запрет записи не держал аренду вечно.
    attested = await is_attested(run.room, run.task_id)
    batch = None
    try:
        if not attested:  # до чтения: молчание брокера не стоит живому прогону аренды
            await _extend(who, run)
        if run.outcome is None:
            batch = await broker.events(run.run_id, run.after_seq)
            run.read_at = time.monotonic()
            await _observe(who, run, batch.events, evidence)
        if batch is not None:
            run.after_seq = batch.next_after_seq
            run.end(outcome_of(batch.events) or (
                RunOutcome("failed", "run finished without terminal") if batch.finished else None))
            if not attested:
                await _report_quietly(who, run, batch.events)
        if attested and run.outcome is None:
            await _cancel_quietly(broker, run.run_id)
            run.outcome = RunOutcome("cancelled", "attested card: only dot may finish it")
        if run.outcome is not None:
            await _finish(who, broker, run, run.outcome)
            return True
    except StaleLease:
        await _drop(broker, run)
        return True
    return False
