"""Refresh the evidence for passive release waits outside task transactions."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.delivered import DEPLOYED
from vera_shared.office.janitor.github import get_cache, pr_statuses
from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.release_wait import CLOSED_UNMERGED, release_reason, release_ref
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import LIVE_STATUSES

log = logging.getLogger(__name__)
CHECK_EVERY = timedelta(minutes=5)
_checked_at: datetime | None = None
_turns: dict[str, dict[PrRef, None]] = {}


async def _check(room: str, refs: list[PrRef]) -> dict[PrRef, PrStatus | None]:
    """One full API budget for the first uncached PR. Later PRs share any remainder."""
    current = dict.fromkeys(refs)
    queue = dict.fromkeys(ref for ref in _turns.get(room, {}) if ref in current)
    queue.update(current)
    ordered = list(queue)
    cache, stamp = get_cache(), time.monotonic()
    # None can mean a failure, a partial check or no attempt. Only the first
    # uncached PR had a full turn for sure. Rotate it even if the client raises.
    first = next((ref for ref in ordered if cache.get(ref, stamp) is None), None)
    if first is not None:
        queue[first] = queue.pop(first)
    _turns[room] = queue
    try:
        statuses = await pr_statuses(ordered, calls=4)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        # The client caches complete results as it goes, before parsing the next response.
        log.warning("PR release response incomplete: %s", type(exc).__name__)
        stamp = time.monotonic()
        statuses = {ref: cache.get(ref, stamp) for ref in ordered}
    for ref in ordered:
        if statuses.get(ref) is not None:
            del queue[ref]
    return statuses


def _stage(status: PrStatus) -> str | None:
    if status.deployed:
        return DEPLOYED
    if status.merged:
        return "влит, ждёт подтверждённой выкладки"
    if status.state == "closed":
        return CLOSED_UNMERGED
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
                or row.recovery_hold or owner_wait(row)
                or row.pending_handoff_to):
            return
        label = (await attention_map(db, [row], now))[key]
        if label.owner_paused or label.state == "paused":
            return
        row.waiting_reason = reason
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
        ).order_by(Task.waiting_until, Task.task_id)))
    selected = [(row, ref) for row in rows if (ref := release_ref(row)) is not None]
    if not selected:
        _turns.pop(room, None)
        return
    statuses = await _check(room, [ref for _, ref in selected])
    for snapshot, ref in selected:
        status = statuses.get(ref)
        if status is not None and (stage := _stage(status)) is not None:
            await _record(snapshot, ref, status, stage, now)
