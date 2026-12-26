"""Refresh the evidence for passive release waits outside task transactions."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.dispatcher_names import DISPATCHER
from vera_shared.office.janitor.github import pr_statuses
from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.room.release_wait import release_reason, release_ref
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import LIVE_STATUSES

CHECK_EVERY = timedelta(minutes=5)
_checked_at: datetime | None = None


def _stage(status: PrStatus) -> str | None:
    if status.deployed:
        return "выкладка подтверждена, ждёт приёмки"
    if status.merged:
        return "влит, ждёт подтверждённой выкладки"
    if status.state == "closed":
        return "закрыт без слияния, решение у координатора"
    return "открыт, ждёт ревью или выпуска" if status.state == "open" else None


def _revision(row: Task) -> tuple[str, int, datetime, str | None]:
    return row.status, row.fencing_token, row.updated_at, row.waiting_reason


async def _record(snapshot: Task, ref: PrRef, status: PrStatus, stage: str, now: datetime) -> None:
    reason = release_reason(snapshot.waiting_reason or "", stage)
    if snapshot.waiting_reason == reason:
        return
    async with get_session() as db:
        key = snapshot.room, snapshot.task_id
        row = await db.get(Task, key, with_for_update=True)
        if (row is None or _revision(row) != _revision(snapshot)
                or row.recovery_hold or row.waiting_decision_owner in {"owner", "dima"}
                or row.pending_handoff_to):
            return
        if (await attention_map(db, [row], now))[key].owner_paused:
            return
        row.waiting_reason = reason
        row.waiting_decision_owner = row.waiting_decision_owner or DISPATCHER
        row.updated_at = now
        await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action",
                           agent="watchdog", source_kind=SERVICE, fencing_token=row.fencing_token,
                           text=reason, data={"action": "pr_release_wait", "pr": ref.url, "stage": stage,
                                              "merge_sha": status.merge_sha, "deploy_run": status.deploy_run_url})


async def refresh_release_waits(room: str, now: datetime) -> None:
    global _checked_at
    if _checked_at and now - _checked_at < CHECK_EVERY:
        return
    _checked_at = now
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(
            Task.room == room, Task.status.in_(LIVE_STATUSES), Task.waiting_until.is_not(None),
            or_(Task.lease_holder.is_(None), Task.lease_until <= now),
        ).order_by(Task.waiting_until)))
    selected = [(row, ref) for row in rows if (ref := release_ref(row)) is not None]
    if not selected:
        return
    statuses = await pr_statuses(list(dict.fromkeys(ref for _, ref in selected)), calls=4)
    for snapshot, ref in selected:
        status = statuses.get(ref)
        if status is not None and (stage := _stage(status)) is not None:
            await _record(snapshot, ref, status, stage, now)
