"""Состояние очереди старых операций: курсор, итоги прохода и места чтения хранятся одной записью."""
from __future__ import annotations

from typing import Any

from vera_shared.db.engine import get_session

from dashboard.console.studio_team import repo

STATE = "finance_backlog"


async def state() -> dict[str, Any]:
    async with get_session() as s:
        return await repo.get_body(s, STATE, "self", lock=False) or {}


async def save_state(body: dict[str, Any]) -> None:
    async with get_session() as s:
        await repo.upsert(s, STATE, "self", body)
        await s.commit()
