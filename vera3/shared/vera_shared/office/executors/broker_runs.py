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
from dataclasses import dataclass, field
from datetime import UTC, datetime

from vera_shared.db.engine import get_session
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.office.executors.broker_evidence import WorkspaceEvidenceSink, evidence_from
from vera_shared.office.executors.broker_port import BrokerEvent, BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_pr import PullRequest, open_pull_request
from vera_shared.office.executors.broker_progress import (
    RunOutcome,
    checkpoint_note,
    full_sha,
    outcome_of,
    progress_text,
    publication_line,
)
from vera_shared.office.executors.broker_release import request_release
from vera_shared.room import task_lifecycle, task_progress
from vera_shared.room.owner_block import OwnerBlock
from vera_shared.room.task_errors import StaleLease, TaskBusy, TaskNotFound
from vera_shared.room.task_lease import held_row
from vera_shared.voice_help.attest_state import is_attested

log = logging.getLogger(__name__)

LEASE_S = 900
EXTEND_EVERY_S = LEASE_S / 3
#: completed — не done: ветка и PR ждут проверки DOT, слияние — отдельный шаг
RELEASE_STATUS = {"completed": "blocked"}


@dataclass(frozen=True)
class LeaseHolder:
    principal: str
    instance: str
    instance_id: str
    epoch: int
    capability: str


@dataclass
class ActiveRun:
    room: str
    task_id: str
    fencing: int
    run_id: int
    after_seq: int = 0
    extended_at: float = field(default_factory=time.monotonic)
    started: float = field(default_factory=time.monotonic)
    usage: dict[str, int] = field(default_factory=dict)
    usage_seq: int = -1
    base_branch: str = "master"
    published: dict | None = None
    outcome: RunOutcome | None = None
    cancelled: bool = False
    pr: PullRequest | None = None
    release_request: str | None = None

    @property
    def active(self) -> bool:
        """The broker may still work on it: no terminal event, or parked on quota."""
        return self.outcome is None or (self.outcome.kind == "quota" and not self.cancelled)

    def add_usage(self, seq: int, payload: dict) -> None:
        """A CLI may report several turns. A replayed page never adds the same turn twice."""
        if seq <= self.usage_seq:
            return
        self.usage_seq = seq
        for key, target in (("input_tokens", "tokens_in"), ("output_tokens", "tokens_out"),
                            ("cache_read_tokens", "cache_read_tokens")):
            value = payload.get(key)
            if type(value) is int and value >= 0:
                self.usage[target] = self.usage.get(target, 0) + value


async def report(who: LeaseHolder, run: ActiveRun, text: str) -> None:
    await task_progress.progress(room=run.room, task_id=run.task_id, agent=who.principal,
                                 fencing_token=run.fencing, result=text, instance=who.instance)


async def release_run(who: LeaseHolder, run: ActiveRun, status: str, note: str) -> None:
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
            await held_row(s, run.room, run.task_id, who.principal, run.fencing, who.instance)
    except (StaleLease, TaskNotFound):
        return False
    return True


async def _cancel_quietly(broker: BrokerJobs, run_id: int) -> None:
    try:
        await broker.cancel(run_id)
    except BrokerRefused as exc:
        log.warning("broker run %s cancel refused: %s", run_id, exc.code)


def settled(run: ActiveRun, outcome: RunOutcome) -> tuple[str, str]:
    """Статус и заметка, с которыми карточка освобождается после конца прогона."""
    note = checkpoint_note(run.run_id, run.after_seq, outcome)
    if outcome.kind == "completed" and (line := publication_line(
            run.published, run.pr.url if run.pr else None, run.pr.reason if run.pr else None,
            run.release_request)):
        note = f"{line} — {note}"
    return RELEASE_STATUS.get(outcome.kind, "open"), note[:4000]


async def _hand_over(who: LeaseHolder, run: ActiveRun, published: dict) -> None:
    """PR и запрос на выпуск. Сделанное помнит прогон: повтор release их не повторяет."""
    if run.pr is None:
        try:
            run.pr = await open_pull_request(published, run.base_branch, run.task_id)
        except Exception as exc:  # отмена (CancelledError) проходит дальше
            log.warning("PR of broker run %s: %s", run.run_id, type(exc).__name__)
            run.pr = PullRequest(None, "internal_error")
    if run.pr.url and run.release_request is None:
        run.release_request = await request_release(
            sender=who.principal, room=run.room, task_id=run.task_id, run_id=run.run_id,
            fencing=run.fencing, pr_url=run.pr.url, sha=full_sha(published))


async def _finish(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                  outcome: RunOutcome) -> None:
    if run.active:
        try:
            await broker.cancel(run.run_id)
        except Exception:
            await release_run(who, run, "blocked",
                              f"checkpoint: verify cancellation of broker run {run.run_id}")
            return
        run.cancelled = True
    unpublished = bool(run.published and run.published.get("error_class"))
    if run.room == "main":
        await save_receipt("office-run", run.run_id,
                           {**run.usage, "latency_ms": round((time.monotonic() - run.started) * 1000)},
                           agent=who.principal, task_id=run.task_id,
                           success=outcome.kind == "completed" and not unpublished)
    if (outcome.kind == "completed" and not unpublished
            and run.published and run.published.get("branch")):
        await _hand_over(who, run, run.published)
    status, note = settled(run, outcome)
    await release_run(who, run, status, note)


async def _observe(who: LeaseHolder, run: ActiveRun, events: tuple[BrokerEvent, ...],
                   evidence: WorkspaceEvidenceSink) -> None:
    now = datetime.now(UTC)
    for event in events:
        if event.type == "usage":
            run.add_usage(event.seq, event.payload)
        elif event.type == "workspace.ready":
            run.base_branch = str(event.payload.get("branch") or run.base_branch)
        elif event.type == "workspace.published":
            run.published = dict(event.payload)
        seen = evidence_from(event, principal=who.principal, instance_id=who.instance_id,
                             epoch=who.epoch, capability=who.capability, run_id=run.run_id,
                             now=now)
        if seen is not None:
            await evidence.observed(seen)


async def pump_run(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                   evidence: WorkspaceEvidenceSink) -> bool:
    """Один шаг прогона; True — прогон для Офиса закончен (аренда отпущена или потеряна)."""
    if not await lease_held(who, run):
        log.warning("lease of %s/%s no longer held; dropping broker run %s",
                    run.room, run.task_id, run.run_id)
        if run.active:
            await _cancel_quietly(broker, run.run_id)
        return True
    # Такой карточке офер не выдаётся; проверка — чтобы запрет записи не держал аренду вечно.
    attested = await is_attested(run.room, run.task_id)
    batch = None
    if run.outcome is None:
        batch = await broker.events(run.run_id, run.after_seq)
        await _observe(who, run, batch.events, evidence)
    try:
        if batch is not None:
            if not attested and (text := progress_text(batch.events)) is not None:
                await report(who, run, text)
            run.after_seq = batch.next_after_seq
            run.outcome = outcome_of(batch.events)
            if run.outcome is None and batch.finished:
                run.outcome = RunOutcome("failed", "run finished without terminal")
        if attested and run.outcome is None:
            await _cancel_quietly(broker, run.run_id)
            run.outcome = RunOutcome("cancelled", "attested card: only dot may finish it")
        if not attested and time.monotonic() - run.extended_at >= EXTEND_EVERY_S:
            await task_lifecycle.update(room=run.room, task_id=run.task_id, agent=who.principal,
                                        fencing_token=run.fencing, extend_seconds=LEASE_S,
                                        instance=who.instance)
            run.extended_at = time.monotonic()
        if run.outcome is not None:
            await _finish(who, broker, run, run.outcome)
            return True
    except StaleLease:
        log.warning("lease of %s/%s lost; dropping broker run %s",
                    run.room, run.task_id, run.run_id)
        if run.active:
            await _cancel_quietly(broker, run.run_id)
        return True
    return False
