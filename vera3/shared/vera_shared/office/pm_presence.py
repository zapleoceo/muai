"""Server-owned presence state for a single authenticated Room connection."""
from __future__ import annotations

from datetime import datetime, timedelta

KEY = "_pm_presence"
LISTENER = "_office_listener"
PULSE_INTERVAL_S = 30
PULSE_TTL_S = 180
#: The longest poll interval a session may declare. A slower cycle is not a Room listener.
MAX_POLL_S = 1800
REPORT_INTERVAL = timedelta(minutes=30)
SYNC_GRACE = timedelta(minutes=2)
POLL_KEY = "_passport_poll"
#: Server-only archive mark: {"at", "reason"}, see room.registration_cleanup.
ARCHIVED_KEY = "_archived"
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


def _mark(info: dict, epoch: int, room: str) -> dict | None:
    mark = info.get(LISTENER)
    if not isinstance(mark, dict) or mark.get("epoch") != epoch or mark.get("room") != room:
        return None
    if not mark.get("session") or mark["session"] != info.get("session"):
        return None
    return mark


def declared_poll(info: dict, epoch: int, room: str) -> int:
    """Seconds between returns to room_inbox_wait that the session announced in this epoch, 0 if none.

    A session that walks its work once per cycle cannot answer faster than its cycle."""
    mark = _mark(info, epoch, room)
    value = mark.get("poll_s") if mark else None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return 0
    return min(value, MAX_POLL_S)


def listening_at(info: dict, epoch: int, room: str, now: datetime) -> datetime | None:
    """Verified Room listener, separate from registration and general activity.

    A declared poll interval keeps the session listening until its next return plus one TTL."""
    mark = _mark(info, epoch, room)
    if not mark:
        return None
    try:
        at = datetime.fromisoformat(mark["at"])
    except (KeyError, TypeError, ValueError):
        return None
    ttl = timedelta(seconds=PULSE_TTL_S + declared_poll(info, epoch, room))
    return at if at.tzinfo is None and at <= now < at + ttl else None


def pool_ready(info: dict, epoch: int, room: str, now: datetime) -> bool:
    """The session asked for common pool work in its current Room poll. Polling alone is not consent."""
    return bool(listening_at(info, epoch, room, now) and info[LISTENER].get("pool") is True)


def is_archived(info: dict | None, seen: datetime) -> bool:
    """The mark holds while the instance stays silent. Any later contact brings it back."""
    mark = (info or {}).get(ARCHIVED_KEY)
    return isinstance(mark, dict) and seen.isoformat() <= mark.get("at", "")


def detached(info: dict, epoch: int, seen: datetime) -> bool:
    if is_archived(info, seen):
        return True
    if str(info.get("archived", "")).casefold() == "true" or info.get("status") == "archived":
        return True
    state = info.get(KEY)
    if not isinstance(state, dict) or state.get("epoch") != epoch:
        return False
    return state.get("status") == "archived" or (
        state.get("status") == "offline" and seen.isoformat() <= state.get("seen", ""))
