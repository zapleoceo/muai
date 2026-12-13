"""Прогон брокера под арендой задачи: события → room_task_progress с fencing экземпляра,
продление аренды, завершение fenced release с чекпоинтом.

Все записи в задачу идут через held_row (principal, instance, epoch, fencing): потерянная
аренда даёт StaleLease, и тогда прогон брокера отменяется, а в задачу ничего не пишется.
Тихий прогон без событий ничего не пишет, поэтому аренда сверяется тем же held_row на
каждом шаге до чтения событий: иначе он работал бы рядом с новым держателем."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_evidence import WorkspaceEvidenceSink, evidence_from
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_progress import (
    RunOutcome,
    checkpoint_note,
    outcome_of,
    progress_text,
)
from vera_shared.room import task_lifecycle, task_progress
from vera_shared.room.task_errors import StaleLease, TaskNotFound
from vera_shared.room.task_lease import held_row

log = logging.getLogger(__name__)

LEASE_S = 900
EXTEND_EVERY_S = LEASE_S / 3
#: completed — не done: сделанное ждёт проверки, исполнитель профиля ничего не пушит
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


async def report(who: LeaseHolder, run: ActiveRun, text: str) -> None:
    await task_progress.progress(room=run.room, task_id=run.task_id, agent=who.principal,
                                 fencing_token=run.fencing, result=text, instance=who.instance)


async def release_run(who: LeaseHolder, run: ActiveRun, status: str, note: str) -> None:
    await task_lifecycle.release(room=run.room, task_id=run.task_id, agent=who.principal,
                                 fencing_token=run.fencing, status=status, note=note,
                                 instance=who.instance)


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


async def _finish(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                  outcome: RunOutcome) -> None:
    if outcome.kind == "quota":
        await _cancel_quietly(broker, run.run_id)  # задача уходит другому, а не ждёт сброса
    await release_run(who, run, RELEASE_STATUS.get(outcome.kind, "open"),
                      checkpoint_note(run.run_id, run.after_seq, outcome))


async def pump_run(who: LeaseHolder, broker: BrokerJobs, run: ActiveRun,
                   evidence: WorkspaceEvidenceSink) -> bool:
    """Один шаг прогона; True — прогон для Офиса закончен (аренда отпущена или потеряна)."""
    if not await lease_held(who, run):
        log.warning("lease of %s/%s no longer held; cancelling broker run %s",
                    run.room, run.task_id, run.run_id)
        await _cancel_quietly(broker, run.run_id)
        return True
    batch = await broker.events(run.run_id, run.after_seq)
    now = datetime.now(UTC)
    for event in batch.events:
        seen = evidence_from(event, principal=who.principal, instance_id=who.instance_id,
                             epoch=who.epoch, capability=who.capability, run_id=run.run_id,
                             now=now)
        if seen is not None:
            await evidence.observed(seen)
    try:
        if (text := progress_text(batch.events)) is not None:
            await report(who, run, text)
        run.after_seq = batch.next_after_seq
        if (outcome := outcome_of(batch.events)) is not None:
            await _finish(who, broker, run, outcome)
            return True
        if batch.finished:
            await _finish(who, broker, run, RunOutcome("failed", "run finished without terminal"))
            return True
        if time.monotonic() - run.extended_at >= EXTEND_EVERY_S:
            await task_lifecycle.update(room=run.room, task_id=run.task_id, agent=who.principal,
                                        fencing_token=run.fencing, extend_seconds=LEASE_S,
                                        instance=who.instance)
            run.extended_at = time.monotonic()
    except StaleLease:
        log.warning("lease of %s/%s lost; cancelling broker run %s",
                    run.room, run.task_id, run.run_id)
        await _cancel_quietly(broker, run.run_id)
        return True
    return False
