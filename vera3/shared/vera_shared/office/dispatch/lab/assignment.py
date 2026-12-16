"""Project routing for the fixture server. Nothing here contacts an external model."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.messages import add_message
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from .schema import ROOM, SERVICE, Decision

ROSTER = {"Fixture": ("fixture_a", "fixture_b"), "Other": ("fixture_c",)}
ACCEPT = timedelta(seconds=120)


@dataclass(frozen=True)
class ProjectContext:
    project: str
    candidates: tuple[str, ...]
    active: tuple[tuple[str, str | None], ...]


def least_busy(context: ProjectContext) -> str:
    load = [executor for _, executor in context.active]
    return min(context.candidates, key=lambda worker: (load.count(worker), worker))


Picker = Callable[[ProjectContext], str]


async def lock_project(db: AsyncSession, project: str) -> None:
    # Serialize load balancing and work linking only within one synthetic project.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:p, 0))"),
        {"p": f"dispatch-lab:{project}"},
    )


async def _eligible(db: AsyncSession, task: Task) -> bool:
    if (
        task.status != "open"
        or task.lease_holder
        or task.pending_handoff_to
        or task.recovery_hold
        or task.waiting_until
        or task.waiting_reason
        or task.waiting_decision_owner
        or _unconfirmed_voice(task.refs)
        or await attestation_for(db, ROOM, task.task_id)
    ):
        return False
    if await db.scalar(
        select(Question.qid)
        .where(
            Question.room == ROOM,
            Question.task_id == task.task_id,
            Question.status.in_(("open", "answered")),
        )
        .limit(1)
    ):
        return False
    deps = set(task.depends_on)
    return not deps or len(deps) == await db.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.room == ROOM, Task.task_id.in_(deps), Task.status == "done")
    )


async def _wake(db: AsyncSession, decision: Decision, prefix: str) -> None:
    digest = hashlib.sha256(str(decision.task).encode()).hexdigest()
    await add_message(
        db,
        room=ROOM,
        message_id=f"lab-{prefix}-{digest}",
        from_agent=SERVICE,
        to_agent=decision.executor,
        task_id=decision.task,
        status="request",
        body="Fixture task ready for acceptance",
    )


async def assign(db: AsyncSession, decision: Decision, pick: Picker) -> None:
    tid = await db.scalar(
        select(Event.task_id).where(
            Event.room == ROOM, Event.id == decision.sid, Event.kind == "created"
        )
    )
    if not tid:
        decision.outcome = "review"
        return
    decision.task = tid
    project = await db.scalar(select(Task.project).where(Task.room == ROOM, Task.task_id == tid))
    if project not in ROSTER:
        decision.outcome = "review"
        return
    await lock_project(db, project)
    task = await db.get(Task, (ROOM, tid), with_for_update=True)
    if task is None or task.project != project or not await _eligible(db, task):
        decision.outcome = "protected"
        return
    if task.responsible:
        decision.outcome, decision.executor = "already_assigned", task.responsible
        return
    previous = await db.scalar(
        select(Decision.sid).where(
            Decision.source == "created", Decision.task == tid, Decision.outcome == "assigned"
        )
    )
    if previous is not None:
        decision.outcome = "review"
        return
    active = await db.execute(
        select(Task.task_id, func.coalesce(Task.responsible, Task.lease_holder)).where(
            Task.room == ROOM, Task.project == project, Task.status.not_in(("done", "cancelled"))
        )
    )
    context = ProjectContext(project, ROSTER[project], tuple((k, v) for k, v in active))
    worker = pick(context)
    if worker not in context.candidates:
        decision.outcome = "review"
        return
    now = utc_naive_now()
    decision.outcome, decision.executor = "assigned", worker
    decision.due, decision.receipt = now + ACCEPT, "waiting"
    task.responsible, task.updated_at = worker, now
    if not task.next_checkpoint_at or task.next_checkpoint_at > decision.due:
        task.next_checkpoint_at = decision.due
    await record_event(
        db,
        room=ROOM,
        task_id=tid,
        agent=SERVICE,
        source_kind="test",
        kind="metadata_updated",
        data={"responsible": worker, "next_checkpoint_at": task.next_checkpoint_at.isoformat()},
    )
    await _wake(db, decision, "wake")


async def check_receipt(db: AsyncSession, decision: Decision, now: datetime) -> None:
    task = await db.get(Task, (ROOM, decision.task), with_for_update=True)
    if (
        task
        and task.lease_holder == decision.executor
        and task.lease_until
        and task.lease_until > now
    ):
        decision.receipt = "accepted"
    elif not task or task.responsible != decision.executor or not await _eligible(db, task):
        decision.receipt = "protected"
    elif decision.due and decision.due <= now:
        if decision.receipt == "waiting":
            await _wake(db, decision, "remind")
            decision.receipt, decision.due = "reminded", now + ACCEPT
            return
        decision.receipt = "unaccepted"
    else:
        return
    decision.due = None
