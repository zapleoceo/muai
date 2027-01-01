"""Expire unattended waits under the card lock, without inventing an owner answer."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import models_office_broker_runs  # noqa: F401 — expiry updates stored runs
from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office.executors.broker_marks import CHECKED, UNREAD_MAX_S, open_mark
from vera_shared.room.attention import DEFAULT_STALE_WINDOW
from vera_shared.room.owner_block import (
    HOLDER_PAUSE,
    OWNER_PAUSE,
    clear_all_wait,
    last_events,
    owner_wait,
    pause_slots,
    snooze_until,
)
from vera_shared.room.question_wait import question_requeued
from vera_shared.room.release_wait import release_ref
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.transitions import By, return_to_queue


async def _expire_wait(db: AsyncSession, row: RoomTaskRow, now: datetime) -> bool:
    """The caller owns the card lock. True means the card returned to the queue."""
    if row.status in FINAL_STATUSES or release_ref(row):
        return False
    if await under_review(db, row):
        return False
    mark = await open_mark(db, row.room, row.task_id)
    if mark and mark.at + timedelta(seconds=UNREAD_MAX_S) > now:
        return False
    pauses = (await last_events(db, [(row.room, row.task_id)], pause_slots())).get(
        (row.room, row.task_id), {}
    )
    owner_pause = pauses.get(OWNER_PAUSE)
    if owner_pause and owner_pause[1] == "paused":
        return False
    pending = list(
        await db.scalars(
            select(RoomTaskQuestionRow).where(
                RoomTaskQuestionRow.room == row.room,
                RoomTaskQuestionRow.task_id == row.task_id,
                RoomTaskQuestionRow.status == "open",
                ~question_requeued(RoomTaskQuestionRow),
            )
        )
    )
    if any(question.asked_by == "pm" for question in pending):
        return False
    active = {name: event for name, event in pauses.items() if event[1] == "paused"}
    # Only the dated snooze expires; an explicit owner pause takes precedence.
    until = await snooze_until(db, row.room, row.task_id)
    if until and until > now:
        return False
    deadlines = [event[2] + DEFAULT_STALE_WINDOW for event in active.values()]
    deadlines.extend(q.asked_at + DEFAULT_STALE_WINDOW for q in pending)
    if owner_wait(row):
        deadlines.append(row.updated_at + DEFAULT_STALE_WINDOW)
    if not (mark or active or pending or owner_wait(row)):
        return False
    # An explicit timer is the deadline of the current wait, including its questions and pause.
    deadline = row.waiting_until or max(deadlines, default=None)
    if deadline and deadline > now:
        return False
    if not mark and deadline is None:
        return False
    if mark:
        from vera_shared.office.executors.broker_run_store import finish_run

        run = mark.data["broker_run"]
        await record_event(
            db,
            room=row.room,
            task_id=row.task_id,
            kind="progress",
            agent="watchdog",
            source_kind=SERVICE,
            fencing_token=row.fencing_token,
            text="Срок сверки Брокера истёк; постановка закрыта автоматически",
            data={
                "broker_run": {
                    "state": CHECKED,
                    "key": run["key"],
                    "run_id": run.get("run_id"),
                    "repo": run.get("repo"),
                }
            },
        )
        await finish_run(db, run["key"], CHECKED)
    if HOLDER_PAUSE in active:
        await record_event(
            db,
            room=row.room,
            task_id=row.task_id,
            kind="resumed",
            agent="watchdog",
            source_kind=SERVICE,
            fencing_token=row.fencing_token,
            text="Срок паузы истёк",
            data={"by": "holder", "action": "wait_expired"},
        )
    clear_all_wait(row)
    return_to_queue(row, by=By.PM, now=now)
    await record_event(
        db,
        room=row.room,
        task_id=row.task_id,
        kind="watchdog_action",
        agent="watchdog",
        source_kind=SERVICE,
        fencing_token=row.fencing_token,
        text="Срок ожидания истёк. PM вернул карточку в очередь; согласие владельца не получено",
        data={"action": "pm_requeue", "open_questions": [q.qid for q in pending]},
    )
    await db.flush()
    return True
