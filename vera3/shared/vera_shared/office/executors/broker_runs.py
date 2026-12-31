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
from vera_shared.office.auto_release.config import known
from vera_shared.office.executors.broker_alerts import alert_quota_cycle
from vera_shared.office.executors.broker_answers import (
    ANSWER_CHANGED,
    AnswerChanged,
    answer_pending,
)
from vera_shared.office.executors.broker_branch import look_up_branch
from vera_shared.office.executors.broker_check import answered, locate, too_early, unclear
from vera_shared.office.executors.broker_checkpoint import checkpoint_flow, checkpoint_result
from vera_shared.office.executors.broker_ci_github import full_ci
from vera_shared.office.executors.broker_continue_lost import continue_lost
from vera_shared.office.executors.broker_evidence import WorkspaceEvidenceSink, evidence_from
from vera_shared.office.executors.broker_faults import (
    QUOTA_ALERT_LIMIT,
    card_faults,
    temporary_return,
)
from vera_shared.office.executors.broker_guard import handover_problem
from vera_shared.office.executors.broker_instructions import PROPOSED, UNCHECKED
from vera_shared.office.executors.broker_journal import journal, read_rest
from vera_shared.office.executors.broker_lease import lease_held, release_run, report
from vera_shared.office.executors.broker_marks import UNREAD_MAX_S
from vera_shared.office.executors.broker_port import (
    BrokerEvent,
    BrokerEvents,
    BrokerJobs,
    BrokerRefused,
)
from vera_shared.office.executors.broker_pr import PullRequest, open_pull_request
from vera_shared.office.executors.broker_progress import (
    UNCONFIRMED,
    RunOutcome,
    full_sha,
    outcome_of,
    progress_text,
)
from vera_shared.office.executors.broker_run_state import (
    ActiveRun,
    LeaseHolder,
    settled,
)
from vera_shared.office.executors.broker_run_store import LEASE_S, led_by_another
from vera_shared.office.executors.broker_updates import apply_updates
from vera_shared.office.executors.broker_voice import voice_answer
from vera_shared.room import task_update
from vera_shared.room.ci_hand_in import HandIn
from vera_shared.room.task_errors import StaleLease
from vera_shared.voice_help.attest_state import is_attested

log = logging.getLogger(__name__)

EXTEND_EVERY_S = LEASE_S / 3


async def _cancel_quietly(broker: BrokerJobs, run_id: int) -> None:
    try:
        await broker.cancel(run_id)
    except BrokerRefused as exc:
        log.warning("broker run %s cancel refused: %s", run_id, exc.code)


async def _drop(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun) -> None:
    """Аренда чужая: в карточку писать нельзя, известная ветка остаётся только в журнале.
    Прогон, который подхватил другой цикл, идёт дальше."""
    if await led_by_another(who, run):
        log.info("broker run %s goes on under another loop", run.run_id or run.key)
        return
    log.warning("lease of %s/%s lost; dropping broker run %s, branch %s", run.room, run.task_id,
                run.run_id, (run.publication or {}).get("branch") if run.may_have_branch else None)
    if run.active and run.run_id:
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


async def _hand_over(who: LeaseHolder, run: ActiveRun, published: dict, outcome: RunOutcome) -> None:
    """PR и путь серверного выпуска. Повтор освобождения карточки не открывает второй PR."""
    if run.pr is None and (problem := await handover_problem(who, run)) is not None:
        run.pr = PullRequest(None, problem, UNCHECKED)
    if run.pr is None:
        try:
            incomplete = outcome.incomplete
            target = run.request.checkpoint_target if run.request else None
            run.pr = await open_pull_request(published, target or run.base_branch, run.task_id,
                                             run.rework.replaces if run.rework else None,
                                             **({"incomplete": True} if incomplete else {}))
        except Exception as exc:  # отмена (CancelledError) проходит дальше
            log.warning("PR of broker run %s: %s", run.run_id, type(exc).__name__)
            run.pr = PullRequest(None, "internal_error", UNCHECKED)
    if run.pr.url and run.release_request is None:
        run.ci = full_ci(run.project_key, run.pr.url, full_sha(published))
        if run.ci is not None:
            run.release_request = "Выпуск ведёт сервер после проверки CI исходного PR"
            return
        if known(run.pr.url) and PROPOSED not in (run.pr.notice or ""):
            run.release_request = "Выпуск ведёт сервер"
            return
        run.release_request = "Выпуск остановлен: нужно применить служебный патч или уточнить репозиторий"


async def release_stale(who: LeaseHolder, run: ActiveRun, outcome: RunOutcome) -> None:
    """Прогон сделал прежнюю карточку. Его итог назван в заметке, а карточка снова в очереди."""
    await journal(who, run, "settled")
    pub = run.publication or {}
    left = f"; its branch {pub.get('branch')} at {full_sha(pub)} is left as it is" if pub else ""
    reason = {"card_taken": "taken by another holder", ANSWER_CHANGED: "given a new answer"}.get(run.stale or "", "changed")
    await release_run(who, run, "open", (
        f"checkpoint: earlier broker run {run.run_id} ({outcome.kind}) not adopted: the card was "
        f"{reason} since{left}. "
        "The next run does the card as it is now"), "busy")


async def release_settled(who: LeaseHolder, run: ActiveRun, outcome: RunOutcome) -> None:
    """Освобождает карточку с итогом для подхвата серверным выпуском."""
    await apply_updates(who, run)
    status, note = settled(run, outcome)
    if run.stale and status == "blocked" and outcome.kind != "mismatch":
        await release_stale(who, run, outcome)
        return
    temporary: str | None = None
    faults, why = 0, ""
    if status == "open":
        faults = await card_faults(run, outcome)
        temporary, why = temporary_return(run, outcome, faults)
    await journal(who, run, "settled")
    handed_in = status == "blocked" and run.pr is not None and run.pr.url
    ci = (run.ci, HandIn(run.run_id, run.project_key, run.pr.notice)) if run.ci and run.pr else None
    try:
        await release_run(who, run, status, note + why,
                          temporary, review=handed_in or None, ci=ci if handed_in else None,
                          answer=voice_answer(run, outcome))
    except AnswerChanged:
        run.stale = ANSWER_CHANGED
        await release_stale(who, run, outcome)
        return
    if outcome.out_of_quota and faults >= QUOTA_ALERT_LIMIT:
        await alert_quota_cycle(who, run, faults)


async def _finish(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                  outcome: RunOutcome) -> bool:
    """False — отмена не подтверждена: карточка ждёт, иначе рядом встал бы второй прогон."""
    if run.active:
        if too_early(run):
            return False
        try:
            await broker.cancel(run.run_id)
        except Exception as exc:
            return await unclear(who, run, f"cancel: {getattr(exc, 'code', type(exc).__name__)}")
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
    if outcome.kind != "mismatch":
        async with get_session() as s:
            pending_answer = await answer_pending(s, run.room, run.task_id)
        if pending_answer:
            run.stale = ANSWER_CHANGED
            await release_stale(who, run, outcome)
            return True
    if checkpoint_flow(run, outcome):
        verified = await checkpoint_result(who, run, outcome)
        if run.followed_by is not None:
            return True
        if verified:
            await _hand_over(who, run, verified, outcome)
        await release_settled(who, run, outcome)
        return True
    # Остальные ветки сохраняют прежний порядок сдачи.
    if outcome.kind != "mismatch" and not run.stale and not unpublished and pub and pub.get("branch"):
        await _hand_over(who, run, pub, outcome)
    if not await continue_lost(who, run, outcome):
        await release_settled(who, run, outcome)
    return True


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
    await task_update.update(room=run.room, task_id=run.task_id, agent=who.principal,
                             fencing_token=run.fencing, extend_seconds=LEASE_S,
                             instance=who.instance)
    run.extended_at = now


async def _read(broker: BrokerJobs, run: ActiveRun) -> BrokerEvents:
    if not run.catch_up:
        return await broker.events(run.run_id, run.after_seq)
    events, last = await read_rest(broker, run.run_id, run.after_seq)
    return BrokerEvents(events, last, False)


async def pump_run(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                   evidence: WorkspaceEvidenceSink) -> bool:
    """Один шаг прогона; True — прогон для Офиса закончен (аренда отпущена или потеряна)."""
    if not await lease_held(who, run):
        await _drop(who, broker, run)
        return True
    # Такой карточке офер не выдаётся; проверка — чтобы запрет записи не держал аренду вечно.
    attested = await is_attested(run.room, run.task_id)
    batch = None
    try:
        if not attested:  # до чтения: молчание брокера не стоит живому прогону аренды
            await _extend(who, run)
        if not run.run_id:
            return await locate(who, broker, run)
        if run.outcome is None:
            try:
                batch = await _read(broker, run)
            except BrokerRefused as exc:
                return await unclear(who, run, f"events: {exc.code}")
            run.read_at = time.monotonic()
            await answered(who, run)
            await _observe(who, run, batch.events, evidence)
        if not attested:
            await apply_updates(who, run)
        if batch is not None:
            run.after_seq = batch.next_after_seq
            run.end(outcome_of(batch.events) or (
                RunOutcome("failed", "run finished without terminal") if batch.finished else None))
            if not attested and not run.catch_up and not run.updates.reported:
                await _report_quietly(who, run, batch.events)
            run.catch_up = False
        if attested and run.outcome is None:
            await _cancel_quietly(broker, run.run_id)
            run.outcome = RunOutcome("cancelled", "attested card: only dot may finish it")
        if run.outcome is not None:
            return await _finish(who, broker, run, run.outcome)
    except StaleLease:
        await _drop(who, broker, run)
        return True
    return False
