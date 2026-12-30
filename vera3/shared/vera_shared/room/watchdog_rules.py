"""Lease recovery decisions; live holders receive no reminders."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from vera_shared.room.attention import (
    LEASE_EXPIRED,
    Attention,
    humanize,
)

RECOVERY_FACTOR = 2
MIN_LEASE = timedelta(seconds=900)  # нижняя граница «длины аренды»: короткая аренда не делает сторож злее


@dataclass(frozen=True)
class Action:
    kind: str  # вид события журнала: lease_expired | watchdog_action
    text: str
    data: dict[str, Any] = field(default_factory=dict)
    reopen: bool = False
    notify: str | None = None  # кому слать сообщение в комнату
    broadcast: bool = False


def lease_length(lease_until: datetime, claimed_at: datetime | None) -> timedelta:
    span = lease_until - claimed_at if claimed_at else MIN_LEASE
    return max(span, MIN_LEASE)


def decide(task: Any, att: Attention, *, now: datetime, claimed_at: datetime | None,
           expired_seen: bool) -> list[Action]:
    """Only a recovery that returns the card to the queue is recorded."""
    if task.waiting_decision_owner:
        return []
    if att.state == LEASE_EXPIRED and task.lease_until is not None:
        return _expired(task, att, now, claimed_at, expired_seen)
    return []


def _expired(task: Any, att: Attention, now: datetime, claimed_at: datetime | None,
             expired_seen: bool) -> list[Action]:
    marks = [t for t in (task.last_progress_at, claimed_at) if t is not None]
    base = max(marks) if marks else task.lease_until
    idle = now - base
    limit = RECOVERY_FACTOR * lease_length(task.lease_until, claimed_at)
    reopen = idle >= limit
    out: list[Action] = []
    if reopen and not expired_seen:
        out.append(Action("lease_expired", att.label_ru,
                          {"holder": task.lease_holder, "escalated": False}))
    if reopen:
        out.append(Action(
            "watchdog_action",
            f"аренда {task.lease_holder} истекла, прогресса нет {humanize(idle)} "
            f"(порог {humanize(limit)}): задача возвращена в open",
            {"action": "reopen", "holder": task.lease_holder}, reopen=True, broadcast=True))
    return out

