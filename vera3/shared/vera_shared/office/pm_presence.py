"""Server-owned presence state for a single authenticated Room connection."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import NamedTuple

from vera_shared.office.live_signal import FREE, TTL_S, WORKING, gone, last_heard, signal_of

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
OFFLINE = "offline"
#: No signal and no recent call: the session may well be working, nobody can tell.
UNKNOWN = "unknown"
#: Without the program's signal a session with a card in hand may think this long between two calls.
LEASED_SILENCE = timedelta(minutes=15)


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


def connected(seen: datetime, now: datetime) -> bool:
    return seen <= now < seen + timedelta(seconds=PULSE_TTL_S)


class Presence(NamedTuple):
    state: str
    until: datetime | None = None  # when the state changes by itself if nothing more is heard

    @property
    def alive(self) -> bool:
        return self.state in (WORKING, FREE)


def presence(info: dict, epoch: int, status: str, seen: datetime, now: datetime, *, room: str,
             lease_until: datetime | None = None, work_until: datetime | None = None,
             server: bool = False) -> Presence:
    """The one answer to "is it there", for the screens. It gives no readiness, access or work.

    The program's own signal decides. Without it the contact shows that the session is there (a server executor
    pulses, a chat client calls the Office or waits for its messages), and only a started card that it works.
    A connection that never signalled and went quiet is `UNKNOWN`: silence is not proof that it is gone.
    `work_until` is the lease of such a card, `lease_until` of any card in hand."""
    if status == "disabled" or detached(info, epoch, seen, now):
        return Presence(OFFLINE)
    signal = signal_of(info)
    if signal and signal.fresh(now):
        return Presence(signal.state, signal.beat + timedelta(seconds=TTL_S))
    if status in ("offline", "sleeping") or seen > now:
        return Presence(OFFLINE)
    state, until = WORKING if work_until and work_until > now else FREE, seen + timedelta(seconds=PULSE_TTL_S)
    if server:
        return Presence(state, until) if connected(seen, now) else Presence(OFFLINE)
    if listening := listening_at(info, epoch, room, now):
        until = listening + timedelta(seconds=PULSE_TTL_S + declared_poll(info, epoch, room))
    elif lease_until and lease_until > now:
        until = max(until, min(lease_until, seen + LEASED_SILENCE))
    return Presence(state, until) if now < until else Presence(OFFLINE if signal else UNKNOWN)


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
    return isinstance(mark, dict) and last_heard(info, seen).isoformat() <= mark.get("at", "")


def detached(info: dict, epoch: int, seen: datetime, now: datetime | None = None) -> bool:
    """With `now` a session whose program closed or fell silent is detached too."""
    if now is not None and gone(info, seen, now):
        return True
    if str(info.get("archived", "")).casefold() == "true" or info.get("status") == "archived":
        return True
    state = info.get(KEY)
    if not isinstance(state, dict) or state.get("epoch") != epoch:
        return False
    return state.get("status") == "archived" or (
        state.get("status") == "offline" and last_heard(info, seen).isoformat() <= state.get("seen", ""))
