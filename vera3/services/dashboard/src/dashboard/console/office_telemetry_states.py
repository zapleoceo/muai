"""Признаки состояния для текущего среза Офиса: вопросы, паузы, происхождение карточек; без текстов."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.office.batch_stages import Key
from vera_shared.room.owner_block import (
    BY_HOLDER,
    BY_OWNER,
    PAUSE_KINDS,
    parse_snooze,
    snooze_event,
)


async def _clarifications(
    db: AsyncSession, room: str
) -> tuple[dict[str, str], list[tuple[str | None, str, int]]]:
    receipt = aliased(Item)
    status = Item.body["status"].as_string()
    rows = (
        await db.execute(
            select(
                Item.id,
                status,
                Item.body["asked_by"].as_string(),
                receipt.body["decision"].as_string(),
            )
            .outerjoin(
                receipt,
                (receipt.kind == "inbox_receipt") & (receipt.id == Item.id),
            )
            .where(
                Item.kind == CLARIFICATION,
                Item.body["room"].as_string() == room,
                status.in_(("open", "answered")),
            )
        )
    ).all()
    states, groups = {}, []
    for ref, state, author, decision in rows:
        if state == "open" or decision == "pending":
            states[ref] = state
            groups.append((author, state, 1))
    return states, groups


async def _questions(
    db: AsyncSession,
    room: str,
    active: set[str],
) -> tuple[dict[str, set[str]], list[tuple[str | None, str, int]]]:
    rows = (
        await db.execute(
            select(
                Question.task_id,
                Question.asked_by,
                Question.status,
                func.count(Question.qid),
            )
            .where(
                Question.room == room,
                Question.status.in_(("open", "answered")),
                Question.acked_at.is_(None),
            )
            .group_by(Question.task_id, Question.asked_by, Question.status)
        )
    ).all()
    states: dict[str, set[str]] = defaultdict(set)
    groups = []
    for task_id, author, state, count in rows:
        if task_id in active:
            states[task_id].add(state)
            groups.append((author, state, count))
    return states, groups


def _inbox_state(row: Any, questions: dict[str, str]) -> str | None:
    state = questions.get(row.source_ref) if row.source_kind == "event" else None
    if state:
        return "owner" if state == "open" else "answered"
    if row.status == "closed":
        return None
    if row.reaction == "needs_owner":
        return "owner"
    if row.status == "deciding":
        return "review"
    if row.status == "new" or row.decision == "pending":
        return "waiting"
    return None


async def _paused(
    db: AsyncSession, room: str, now: datetime, active: set[str]
) -> tuple[set[str], set[str]]:
    events = (
        await db.execute(
            select(
                Event.task_id,
                Event.kind,
                Event.data["by"].as_string(),
                Event.data["until"].as_string(),
            )
            .where(
                Event.room == room,
                Event.kind.in_(PAUSE_KINDS) | snooze_event(),
            )
            .order_by(Event.id)
        )
    ).all()
    flags: dict[str, set[str]] = defaultdict(set)
    snoozed = set()
    for task_id, kind, who, until in events:
        if task_id not in active:
            continue
        actor = BY_OWNER if who == BY_OWNER else BY_HOLDER
        if kind == "paused":
            flags[task_id].add(actor)
        elif kind == "resumed":
            flags[task_id].discard(actor)
        elif (at := parse_snooze({"until": until})) and at > now:
            snoozed.add(task_id)
        else:
            snoozed.discard(task_id)
    return {task_id for task_id, enabled in flags.items() if enabled}, snoozed


def _task_state(
    row: Any, now: datetime, questions: set[str], paused: bool, snoozed: bool, waiting: set[Key]
) -> str:
    if "open" in questions or row.waiting_decision_owner or row.recovery_hold:
        return "owner"
    if "answered" in questions:
        return "answered"
    if row.status == "blocked":
        return "blocked"
    if paused:
        return "paused"
    if snoozed or (row.waiting_until and row.waiting_until > now):
        return "deferred"
    if row.holder and row.until and row.until > now:
        return "reserved" if (row.room, row.task_id) in waiting else "working"
    return "waiting"


async def _task_origins(db: AsyncSession, room: str) -> set[str]:
    """Recovery also recognizes both the generated identifier and an explicit event ref."""
    rows = await db.execute(select(Task.task_id, Task.refs).where(Task.room == room))
    origins = set()
    for task_id, refs in rows:
        if task_id.startswith("vera-inbox-"):
            origins.add(task_id.removeprefix("vera-inbox-"))
        for ref in refs or []:
            if isinstance(ref, dict) and ref.get("kind") == "event" and ref.get("ref") is not None:
                origins.add(str(ref["ref"]))
    return origins
