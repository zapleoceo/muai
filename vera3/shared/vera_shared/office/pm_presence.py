"""Server-owned presence state for a single authenticated Room connection."""
from __future__ import annotations

from datetime import datetime, timedelta

KEY = "_pm_presence"
LISTENER = "_office_listener"
PULSE_INTERVAL_S = 30
PULSE_TTL_S = 180
REPORT_INTERVAL = timedelta(minutes=30)
SYNC_GRACE = timedelta(minutes=2)
POLL_KEY = "_passport_poll"
EXCLUDED = {"disabled", "offline", "sleeping", "expired", "reconnect", "archived"}


def sync_due(info: dict, epoch: int, seen: datetime) -> datetime | None:
    """Only a private report in this epoch buys a scheduled check-in window."""
    poll = info.get(POLL_KEY)
    if not isinstance(poll, dict) or poll.get("epoch") != epoch or poll.get("reported") is not True:
        return None
    try:
        due = datetime.fromisoformat(poll.get("sync_due", poll.get("due")))
    except (TypeError, ValueError):
        return None
    return due if due.tzinfo is None and seen < due <= seen + REPORT_INTERVAL else None


def presence_deadline(status: str, seen: datetime, now: datetime, ready_until: datetime | None = None,
                      next_sync: datetime | None = None) -> datetime | None:
    """Display presence only. Never confer readiness, project access or listener rights."""
    if next_sync and status == "expired":
        status = "instance_only"  # An expired probe is not a disconnect.
    if status in EXCLUDED or seen > now:
        return None
    deadline = seen + timedelta(seconds=PULSE_TTL_S)
    if next_sync:
        return max(deadline, next_sync + SYNC_GRACE)
    if status == "ready" and ready_until is not None:
        deadline = min(deadline, ready_until)
    return deadline


def active_until(status: str, seen: datetime, now: datetime,
                 ready_until: datetime | None = None, next_sync: datetime | None = None) -> datetime | None:
    deadline = presence_deadline(status, seen, now, ready_until, next_sync)
    return deadline if deadline and now < deadline else None


def connected(status: str, seen: datetime, now: datetime) -> bool:
    return active_until(status, seen, now) is not None


def listening_at(info: dict, epoch: int, room: str, now: datetime) -> datetime | None:
    """Verified Room listener, separate from registration and general activity."""
    mark = info.get(LISTENER)
    if not isinstance(mark, dict) or mark.get("epoch") != epoch or mark.get("room") != room:
        return None
    if not mark.get("session") or mark["session"] != info.get("session"):
        return None
    try:
        at = datetime.fromisoformat(mark["at"])
    except (KeyError, TypeError, ValueError):
        return None
    return at if at.tzinfo is None and connected("listener", at, now) else None


def pool_ready(info: dict, epoch: int, room: str, now: datetime) -> bool:
    """The session asked for common pool work in its current Room poll. Polling alone is not consent."""
    return bool(listening_at(info, epoch, room, now) and info[LISTENER].get("pool") is True)


def detached(info: dict, epoch: int, seen: datetime) -> bool:
    if str(info.get("archived", "")).casefold() == "true" or info.get("status") == "archived":
        return True
    state = info.get(KEY)
    if not isinstance(state, dict) or state.get("epoch") != epoch:
        return False
    return state.get("status") == "archived" or (
        state.get("status") == "offline" and seen.isoformat() <= state.get("seen", ""))
