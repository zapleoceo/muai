"""The live dispatcher's last successful pass, shared with the dashboard workers."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.inbox.live_dispatcher_keys import CONTROL_KIND as CONTROL_KIND
from vera_shared.inbox.live_dispatcher_keys import KEY as KEY
from vera_shared.timeutil import utc_naive_now

KIND = "dispatcher_runtime"
CONTROL_VERSION = 1
FRESH_SECONDS = 60


def configured_live() -> bool:
    return flags.mode("DISPATCHER_MODE") == "live"


def owner_control_available(state: dict[str, Any], now: datetime) -> bool:
    """A current dispatcher must advertise that it follows owner mode changes."""
    if not configured_live() or state.get("mode") != "live" or state.get("error") == "stopped":
        return False
    if state.get("control_version") != CONTROL_VERSION:
        return False
    try:
        age = (now - datetime.fromisoformat(state["checked_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= age <= FRESH_SECONDS


def is_fresh(
    state: dict[str, Any], now: datetime, changed_at: str | None = None, *, status: str = "ok",
) -> bool:
    if state.get("mode") != "live" or state.get("status") != status:
        return False
    try:
        checked = datetime.fromisoformat(state["checked_at"])
        age = (now - checked).total_seconds()
        if changed_at is not None and checked < datetime.fromisoformat(changed_at):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= age <= FRESH_SECONDS


async def read_control() -> dict[str, Any]:
    """Return the owner's live/paused choice independently of worker heartbeats."""
    async with get_session() as db:
        row = await db.get(ConsoleStudioItemRow, (CONTROL_KIND, KEY))
        return dict(row.body) if row and isinstance(row.body, dict) else {}


async def read_state(db: AsyncSession | None = None) -> dict[str, Any]:
    if db is None:
        async with get_session() as opened:
            return await read_state(opened)
    row = ConsoleStudioItemRow
    query = select(row.kind, row.body).where(row.id == KEY, row.kind.in_((KIND, CONTROL_KIND)))
    records = await db.execute(query)
    bodies = {kind: data for kind, data in records if isinstance(data, dict)}
    data = dict(bodies.get(KIND, {}))
    control = bodies.get(CONTROL_KIND, {})
    paused = control.get("mode") == "paused"
    controlled = data.get("control_version") == CONTROL_VERSION
    now = utc_naive_now()
    data["owner_paused"] = paused
    data["owner_control_available"] = owner_control_available(data, now)
    configured = configured_live()
    live = configured and not (controlled and paused)
    change = control.get("changed_at") if controlled else None
    data["owner_pause_confirmed"] = (configured and paused and isinstance(change, str)
                                     and is_fresh(data, now, change, status="paused"))
    data["active"] = live and is_fresh(data, now, change)
    data["fresh_error"] = live and is_fresh(data, now, change, status="error")
    return data


async def active() -> bool:
    return configured_live() and (await read_state())["active"]


async def owns_delivery() -> bool:
    if not configured_live():
        return False
    state = await read_state()
    return state["active"] and state.get("delivery_queue") is True
