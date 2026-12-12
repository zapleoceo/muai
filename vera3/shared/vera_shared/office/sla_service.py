"""Отчёт SLA за окно: задержка захвата от создания задачи и полная — от получения источником."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office import sla_repo
from vera_shared.office.sla import sla_report

DISPATCHER_AGENT = "vera"


async def sla_window(*, since: datetime, until: datetime, room: str = "main") -> dict[str, Any]:
    async with get_session() as s:
        dispatch, full = await sla_repo.capture_latencies(
            s, room=room, since=since, until=until, dispatcher_agent=DISPATCHER_AGENT)
    return {"room": room, "since": since.isoformat(), "until": until.isoformat(),
            "basis": "legacy_claim", "dispatch": asdict(sla_report(dispatch)),
            "full": asdict(sla_report(full))}
