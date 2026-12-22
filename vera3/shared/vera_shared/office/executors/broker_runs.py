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
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.office.executors.broker_evidence import WorkspaceEvidenceSink, evidence_from
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_pr import open_pull_request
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
    title: str = ""
    base_branch: str = "master"
    published: dict | None = None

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
        try:
            await broker.cancel(run.run_id)
        except Exception:
            await release_run(who, run, "blocked",
                              f"checkpoint: verify cancellation of broker run {run.run_id}")
            return
    if run.room == "main":
        await save_receipt("office-run", run.run_id,
                           {**run.usage, "latency_ms": round((time.monotonic() - run.started) * 1000)},
                           agent=who.principal, task_id=run.task_id, success=outcome.kind == "completed")
    note = checkpoint_note(run.run_id, run.after_seq, outcome)
    if outcome.kind == "completed" and run.published and run.published.get("branch"):
        pr = await open_pull_request(run.published, run.base_branch, run.task_id, run.title)
        note = (f"PR {pr.url} — " if pr.url else
                f"ветка {run.published['branch']} (PR не открыт: {pr.reason}) — ") + note
    await release_run(who, run, RELEASE_STATUS.get(outcome.kind, "open"), note[:4000])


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
