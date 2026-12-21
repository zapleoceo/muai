"""Server-owned presence state for a single authenticated Room connection."""
from __future__ import annotations

from datetime import datetime, timedelta

KEY = "_pm_presence"
LISTENER = "_office_listener"
PULSE_INTERVAL_S = 30
PULSE_TTL_S = 180
EXCLUDED = {"disabled", "offline", "sleeping", "expired", "reconnect", "archived"}


def active_until(status: str, seen: datetime, now: datetime,
                 ready_until: datetime | None = None) -> datetime | None:
    if status in EXCLUDED or seen > now:
        return None
    deadline = seen + timedelta(seconds=PULSE_TTL_S)
    if status == "ready" and ready_until is not None:
        deadline = min(deadline, ready_until)
    return deadline if now < deadline else None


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


def detached(info: dict, epoch: int, seen: datetime) -> bool:
    if str(info.get("archived", "")).casefold() == "true" or info.get("status") == "archived":
        return True
    state = info.get(KEY)
    if not isinstance(state, dict) or state.get("epoch") != epoch:
        return False
    return state.get("status") == "archived" or (
        state.get("status") == "offline" and seen.isoformat() <= state.get("seen", ""))
