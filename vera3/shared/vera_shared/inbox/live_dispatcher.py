"""The live dispatcher's last successful pass, shared with the dashboard workers."""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.timeutil import utc_naive_now

KIND = "dispatcher_runtime"
KEY = "live"
FRESH_SECONDS = 60


def configured_live() -> bool:
    return os.getenv("DISPATCHER_MODE", "off").strip().lower() == "live"


def is_fresh(state: dict[str, Any], now: datetime) -> bool:
    if state.get("mode") != "live" or state.get("status") != "ok":
        return False
    try:
        age = (now - datetime.fromisoformat(state["checked_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= age <= FRESH_SECONDS


async def read_state(db: AsyncSession | None = None) -> dict[str, Any]:
    if db is None:
        async with get_session() as opened:
            row = await opened.get(ConsoleStudioItemRow, (KIND, KEY))
    else:
        row = await db.get(ConsoleStudioItemRow, (KIND, KEY))
    data = dict(row.body) if row and isinstance(row.body, dict) else {}
    data["active"] = configured_live() and is_fresh(data, utc_naive_now())
    return data


async def active() -> bool:
    return configured_live() and (await read_state())["active"]
