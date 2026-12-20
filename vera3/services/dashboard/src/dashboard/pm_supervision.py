"""Reconcile overdue Office work without treating a notification as acceptance."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.room.attention import Attention
from vera_shared.room.messages import add_message
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import PERSONAL, area_of, load_rules

log = logging.getLogger(__name__)
_MANAGER = "PM_Astra_Acer"
_TERMINAL = ("done", "cancelled")
_ACTIONS = ("blocked_dispatch", "pm_followup")
_GRACE = timedelta(minutes=2)
_LIMIT = 4


async def _signals(db: AsyncSession, room: str, keys: list[str]) -> dict[str, dict[str, Any]]:
    # Include takeover and owner decisions to invalidate previous reminders.
    result: dict[str, dict[str, Any]] = {}
    entries = await db.execute(select(Event.task_id, Event.id, Event.kind, Event.data, Event.at).where(
        Event.room == room, Event.task_id.in_(keys),
        Event.kind.in_(("watchdog_action", "claimed", "unblocked", "answered", "resumed", "progress")),
    ).order_by(Event.id.desc()))
    for key, ident, kind, data, at in entries:
        if key in result:
            continue
        if kind != "watchdog_action":
            result[key] = {"at": at, "id": ident}
        elif (data or {}).get("action") in _ACTIONS:
            result[key] = {**data, "at": at, "id": ident}
    return result


def _time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if value else None
        return parsed if parsed and parsed.tzinfo is None else None
    except (TypeError, ValueError):
        return None


def _due(row: Task, label: Attention, prior: dict[str, Any], now: datetime) -> datetime | None:
    if (row.status in _TERMINAL or label.state in ("needs_owner", "in_progress")
            or label.owner_paused or (row.waiting_decision_owner == 'owner'
            and row.waiting_until and row.waiting_reason and label.state != 'answered')):
        return None
    if row.waiting_until and row.waiting_until > now and label.state != "answered":
        return None
    # A heartbeat alone is not progress. A timed plan is a deadline, not a permanent exemption.
    if label.state in ("blocked", "paused", "recovery_hold") and row.next_checkpoint_at:
        due = row.next_checkpoint_at
    elif label.state in ("lease_expired", "stale_progress"):
        due = label.since or row.lease_until or row.updated_at
    elif label.state == "handoff_pending":
        due = (row.last_progress_at or prior.get("at") or row.created_at) + _GRACE
    else:
        due = (label.since or row.updated_at) + _GRACE
    if prior.get("action") in _ACTIONS:
        due = max(due, _time(prior.get("due")) or prior["at"] + timedelta(minutes=15))
    return due if due <= now else None


async def _signal(room: str, key: str, now: datetime) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update=True)
        if not row or row.status in _TERMINAL:
            return False
        label = (await attention_map(db, [row], now))[room, key]
        prior = (await _signals(db, room, [key])).get(key, {})
        if _due(row, label, prior, now) is None:
            return False
        attempt = min(6, int(prior.get("attempt", 0)) + 1)
        due = now + timedelta(minutes=min(120, 15 * 2 ** (attempt - 1)))
        external = area_of(row, load_rules()) != PERSONAL or any(
            isinstance(ref, dict) and ref.get("kind") == "jira" for ref in row.refs or ())
        if not row.responsible and not external:
            row.responsible = _MANAGER
        # Do not renew a live lease, erase overdue progress or change an owner's decision.
        if (not row.lease_holder or not row.lease_until or row.lease_until <= now) and (
                not row.next_checkpoint_at or row.next_checkpoint_at < now):
            row.next_checkpoint_at = due
        action = ("Проверь ответственного только в рабочем контуре. Данные в Офис не переноси."
                  if external else
                  "Сверь прогресс, доступы и зависимость. Подтверди приём или организуй передачу "
                  "без прерывания действующей аренды. Укажи результат и срок следующей проверки.")
        body = f"{_MANAGER}, до {due:%d.%m %H:%M} UTC проверь карточку. {action}"
        data = {"action": "pm_followup", "due": due.isoformat(), "state": label.state,
                "responsible": row.responsible, "attempt": attempt, "dispatcher": _MANAGER}
        event = await record_event(db, room=room, task_id=key, kind="watchdog_action", agent="watchdog",
                                   source_kind=SERVICE, text=body, data=data, fencing_token=row.fencing_token)
        digest = sha256(f"{room}:{key}:{event.id}".encode()).hexdigest()[:32]
        await add_message(db, room=room, task_id=key, message_id=f"pm-check-{digest}",
                          from_agent="watchdog", to_agent="dot", body=body, status="blocked")
        return True


async def reconcile_office(now: datetime | None = None) -> list[str]:
    now = now or utc_naive_now()
    room = office_room()
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(Task.room == room, Task.status.not_in(_TERMINAL))))
        if not rows:
            return []
        labels = await attention_map(db, rows, now)
        signals = await _signals(db, room, [row.task_id for row in rows])
        pending = sorted((due, row.task_id) for row in rows
                         if (due := _due(row, labels[room, row.task_id], signals.get(row.task_id, {}), now)))
    sent = []
    for _, key in pending:
        try:
            if await _signal(room, key, now):
                sent.append(key)
        except Exception:
            log.exception("Cannot schedule Office PM check")
        if len(sent) >= _LIMIT:
            break
    return sent
