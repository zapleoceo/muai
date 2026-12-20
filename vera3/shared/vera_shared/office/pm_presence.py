"""Server-owned presence state for a single authenticated Room connection."""
from __future__ import annotations

from datetime import datetime

KEY = "_pm_presence"
PULSE_TTL_S = 60
EXCLUDED = {"disabled", "offline", "sleeping", "expired", "reconnect", "archived"}


def connected(status: str, seen: datetime, now: datetime) -> bool:
    return status not in EXCLUDED and 0 <= (now - seen).total_seconds() <= PULSE_TTL_S


def detached(info: dict, epoch: int, seen: datetime) -> bool:
    if str(info.get("archived", "")).casefold() == "true" or info.get("status") == "archived":
        return True
    state = info.get(KEY)
    if not isinstance(state, dict) or state.get("epoch") != epoch:
        return False
    return state.get("status") == "archived" or (
        state.get("status") == "offline" and seen.isoformat() <= state.get("seen", ""))
