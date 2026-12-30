"""One decision per unresolved block: back to the queue, a question to its holder, or a visible reason."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.office.pm_recovery import recover
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard import pm_blockers, pm_waiting
from dashboard.console.areas import PERSONAL, AreaRules, area_of, load_rules

log = logging.getLogger(__name__)
_GRACE = timedelta(minutes=1)
_CONTROL = timedelta(minutes=15)
_RESET = ("claimed", "unblocked", "resumed")
_FOLLOWED = ("blocked_dispatch", "pm_followup")


def _history(room: str, keys: list[str]) -> Select[Any]:
    """What happened on a card since its last restart, the restart included. One walk over the history."""
    restart = func.max(case((Event.kind.in_(_RESET), Event.id))).over(partition_by=Event.task_id)
    found = select(Event.task_id, Event.kind, Event.id, Event.at, restart.label("restart")).where(
        Event.room == room, Event.task_id.in_(keys), or_(
            Event.kind.in_((*_RESET, "blocked")),
            and_(Event.kind == "released", Event.data["status"].as_string() == "blocked"),
            and_(Event.kind == "watchdog_action", Event.data["action"].as_string().in_(_FOLLOWED)))).subquery()
    return select(found.c.task_id, found.c.kind, found.c.id, found.c.at).where(
        found.c.id >= func.coalesce(found.c.restart, 0)).order_by(found.c.id)


async def _episodes(db: AsyncSession, rows: list[Task]) -> dict[str, tuple[int, datetime]]:
    """The event that opened the episode and its time. Heartbeats, a repeated block and release-to-blocked do not count.

    A card may be blocked again with no block event and under the same fence, so the restart itself names the episode."""
    episodes = {r.task_id: (0, r.updated_at) for r in rows}
    blocked: set[str] = set()
    for key, kind, ident, at in await db.execute(_history(rows[0].room, list(episodes))):
        if kind in _RESET:
            episodes[key] = (ident, at)
            blocked.discard(key)
        elif kind == "watchdog_action":
            episodes.pop(key, None)
        elif key in episodes and key not in blocked:
            episodes[key] = (ident, at)
            blocked.add(key)
    return episodes


def _eligible(row: Task, now: datetime) -> bool:
    return (row.status == "blocked" and not row.pending_handoff_to
            and not any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in row.refs or ())
            and not row.recovery_hold and not owner_wait(row)
            and not (row.waiting_decision_owner and not row.waiting_until)
            and (row.waiting_until is None or row.waiting_until <= now))


async def _send(room: str, key: str, now: datetime, rules: AreaRules | None = None) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update=True)
        if not row or not _eligible(row, now) or area_of(row, rules or load_rules()) != PERSONAL:
            return False
        episode = (await _episodes(db, [row])).get(key)
        if not episode or episode[1] > now - _GRACE:
            return False
        label = (await attention_map(db, [row], now))[room, key]
        if label.state != "blocked" or label.owner_paused:
            return False
        if await attestation_for(db, room, key) or await under_review(db, row):
            return False
        if await recover(db, row, label, now):
            return True
        due = now + _CONTROL
        # Self-pickup: the signal must not name an owner or delay a dependency recovery.
        own = is_self_pickup(row.project)
        if not own and not is_personal(row) and not (row.responsible or "").strip():
            row.responsible = PM_WAITING_ASSIGNEE
        if is_personal(row):
            # The coordinators share the developer account. The card keeps one visible reason instead.
            await record_event(db, room=room, task_id=key, kind="watchdog_action", agent="watchdog",
                               fencing_token=row.fencing_token, source_kind=SERVICE,
                               text=pm_waiting.REASONS[pm_waiting.PRIVATE],
                               data={"action": "blocked_dispatch", "state": "blocked", "due": due.isoformat(),
                                     "parked": pm_waiting.PRIVATE, "responsible": row.responsible})
            return True
        held = pm_blockers.held(row, now)
        if not own:
            if not row.next_checkpoint_at or row.next_checkpoint_at <= now:
                row.next_checkpoint_at = due
            else:
                due = min(due, row.next_checkpoint_at)
            row.updated_at = now
        target = (row.holder_session or row.lease_holder) if held else PM_WAITING_ASSIGNEE
        body = (f"{target}, карточка заблокирована. До {due:%d.%m %H:%M} UTC запиши, что мешает и что нужно "
                "для продолжения. Если помеха снята, продолжай работу. Если нет, верни карточку в очередь."
                if held else pm_waiting.REASONS[pm_waiting.PM])
        await record_event(db, room=room, task_id=key, kind="watchdog_action", agent="watchdog",
                           fencing_token=row.fencing_token, source_kind=SERVICE, text=body,
                           data={"action": "blocked_dispatch", "dispatcher": target,
                                 "due": due.isoformat(), "responsible": row.responsible, "state": "blocked",
                                 "parked": pm_waiting.HOLDER if held else pm_waiting.PM})
        if not held:
            return True
        digest = sha256(f"{key}|{row.fencing_token}|{episode[0]}".encode()).hexdigest()[:32]
        await add_message(db, room=room, task_id=key, message_id=f"watchdog-block-{digest}",
                          from_agent="watchdog", to_agent=row.lease_holder, body=body, status="request")
        return True


async def _return_remarks(keys: list[str], room: str, now: datetime) -> list[str]:
    """QA may refuse the work long after the block was signalled, so this does not depend on the episode."""
    returned = []
    for key in keys:
        try:
            async with get_session() as db:
                row = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
                if row and _eligible(row, now) and not await attestation_for(db, room, key):
                    label = (await attention_map(db, [row], now))[room, key]
                    if await pm_blockers.requeue(db, row, label, now):
                        returned.append(key)
        except Exception:
            log.exception("Blocked card %s/%s: remarks were not returned", room, key)
    return returned


async def dispatch_blocked(now: datetime | None = None) -> list[str]:
    """New blocks take priority. Catch up at most one historical block per pass. A failed card does not stop the others."""
    now = now or utc_naive_now()
    room = office_room()
    rules = load_rules()
    async with get_session() as db:
        rows = [r for r in await db.scalars(select(Task).where(Task.room == room, Task.status == "blocked"))
                if _eligible(r, now) and area_of(r, rules) == PERSONAL]
        if not rows:
            return []
    sent = await _return_remarks([r.task_id for r in rows if not pm_blockers.held(r, now)], room, now)
    async with get_session() as db:
        rows = [r for r in rows if r.task_id not in sent]
        if not rows:
            return sent
        attention = await attention_map(db, rows, now)
        rows = [r for r in rows if attention[room, r.task_id].state == "blocked"]
        episodes = await _episodes(db, rows) if rows else {}
    due = sorted((at, key) for key, (_, at) in episodes.items() if at <= now - _GRACE)
    due.sort(key=lambda item: now - item[0] >= 2 * _GRACE)
    for at, key in due:
        try:
            done = await _send(room, key, now, rules)
        except Exception:
            log.exception("Blocked card %s/%s: the signal failed", room, key)
            continue
        if done:
            sent.append(key)
            if now - at >= 2 * _GRACE:
                break
    return sent
