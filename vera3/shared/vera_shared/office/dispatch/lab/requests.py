"""Correlate project messages. Untrusted senders never reach the text projection."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import validate_open_fields

from .assignment import ROSTER, lock_project
from .schema import ROOM, SERVICE, Decision

GRACE = timedelta(seconds=5)
# Trusted synthetic envelope: account, source type/project, recipient and status.
# Never derive this trust boundary from title, subject, body or reply target.
_ROUTES = {f"fixture_project_{name}": name for name in ROSTER}
_REQUEST = (
    Message.room == ROOM,
    Message.from_agent == "fixture_sender",
    Message.from_session.in_(_ROUTES),
    Message.to_agent.in_(("fixture_pm", "fixture_agent")),
    Message.status.in_(("info", "question")),
)
Classifier = Callable[[str], str]


def fixture_topic(body: str) -> str:
    """Deterministic substitute for text classification. One synthetic subject per work item."""
    return " ".join(body.casefold().split())


async def receive(db: AsyncSession, decision: Decision, classify: Classifier) -> None:
    row = (
        await db.execute(
            select(Message.from_session, Message.in_reply_to).where(
                *_REQUEST, Message.id == decision.sid, Message.task_id.is_(None)
            )
        )
    ).one_or_none()
    if not row:
        decision.outcome = "excluded"
        return
    project = _ROUTES[row.from_session]
    await lock_project(db, project)
    if row.in_reply_to:
        decision.work = await db.scalar(
            select(Decision.work)
            .join(Message, Message.id == Decision.sid)
            .where(
                Decision.source == "message",
                Message.room == ROOM,
                Message.from_session == row.from_session,
                Message.message_id == row.in_reply_to,
            )
        )
    if not decision.work:
        body = await db.scalar(select(Message.body).where(*_REQUEST, Message.id == decision.sid))
        topic = classify(body or "")
        if not topic:
            decision.outcome = "review"
            return
        decision.work = project + ":" + hashlib.sha256(topic.encode()).hexdigest()
    decision.outcome, decision.due = "pending", decision.arrived + GRACE


async def _match(db: AsyncSession, work: str, project: str) -> set[str]:
    # A task may reference a request directly or via a task-bound Room reply.
    ids = set(
        (
            await db.scalars(
                select(Message.message_id)
                .join(Decision, Decision.sid == Message.id)
                .where(Message.room == ROOM, Decision.work == work, Decision.source == "message")
            )
        ).all()
    )
    targets = set(
        (
            await db.scalars(
                select(Decision.task).where(Decision.work == work, Decision.task.is_not(None))
            )
        ).all()
    )
    replies = select(Message.task_id).where(
        *_REQUEST,
        Message.from_session == f"fixture_project_{project}",
        Message.in_reply_to.in_(ids),
        Message.task_id.is_not(None),
    )
    targets.update((await db.scalars(replies)).all())
    refs = {"room-message:" + mid for mid in ids}
    tasks = await db.execute(
        select(Task.task_id, Task.refs).where(Task.room == ROOM, Task.project == project)
    )
    return {
        tid
        for tid, links in tasks
        if tid in targets
        or any(link.get("kind") == "source" and link.get("ref") in refs for link in links)
    }


async def _link(db: AsyncSession, work: str, now: datetime) -> bool:
    project, digest = work.split(":", 1)
    await lock_project(db, project)
    pending = (Decision.work == work, Decision.outcome == "pending")
    item = await db.scalar(select(Decision).where(*pending).order_by(Decision.sid).limit(1))
    if item is None:
        return False
    matches = await _match(db, work, project)
    if len(matches) > 1:
        await db.execute(update(Decision).where(*pending).values(outcome="review", due=None))
        return False
    tid = next(iter(matches), None)
    if not tid:
        if not item.due or item.due > now:
            return False
        mid = await db.scalar(select(Message.message_id).where(*_REQUEST, Message.id == item.sid))
        tid = f"lab-{project}-{digest}"
        if await db.get(Task, (ROOM, tid)):
            await db.execute(update(Decision).where(*pending).values(outcome="review", due=None))
            return False
        fields = validate_open_fields(
            tid,
            project=project,
            priority=2,
            auto_pickup=False,
            next_action="Review synthetic project request",
            depends_on=None,
            responsible=None,
            refs=[{"kind": "source", "ref": f"room-message:{mid}"}],
        )
        db.add(Task(room=ROOM, task_id=tid, title="Fixture request", created_by=SERVICE, **fields))
        await record_event(
            db, room=ROOM, task_id=tid, agent=SERVICE, kind="created", source_kind="test"
        )
        return True
    owner = await db.scalar(select(Task.responsible).where(Task.room == ROOM, Task.task_id == tid))
    # Another timer may see the card before its created row has been claimed.
    # Look it up by the source ID. Decision.task is only set at assignment time.
    if not owner and await db.scalar(
        select(Event.id)
        .join(Decision, Decision.sid == Event.id)
        .where(
            Event.room == ROOM,
            Event.task_id == tid,
            Event.kind == "created",
            Decision.source == "created",
            Decision.decided.is_(None),
        )
        .limit(1)
    ):
        # The created row is itself durable work. Do not spin on the expired grace timer.
        await db.execute(update(Decision).where(*pending).values(task=tid, due=None))
        return False
    await db.execute(
        update(Decision)
        .where(*pending)
        .values(task=tid, executor=owner, outcome="linked" if owner else "review", due=None)
    )
    return False


async def link_pending(db: AsyncSession, now: datetime) -> bool:
    created = False
    work_items = (
        await db.scalars(
            select(Decision.work)
            .where(Decision.outcome == "pending")
            .distinct()
            .order_by(Decision.work)
        )
    ).all()
    for work in work_items:
        if work and await _link(db, work, now):
            created = True
    return created
