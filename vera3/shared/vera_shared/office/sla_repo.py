"""SQL замера SLA: задержка от создания задачи до первого захвата исполнителем."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CAPTURE_KINDS = ("claimed", "handoff_accept", "offer_accepted")

# Окно — по created_at задачи; тестовые комнаты и проект Sandbox не в выборке.
# full — от получения источником (room_task_origin.created_at), если задача пришла через intake.
_SQL = text("""
SELECT EXTRACT(EPOCH FROM (c.at - t.created_at)) AS latency,
       EXTRACT(EPOCH FROM (c.at - coalesce(o.created_at, t.created_at))) AS full_latency
FROM room_tasks t
LEFT JOIN room_task_origin o ON o.room = t.room AND o.task_id = t.task_id
LEFT JOIN LATERAL (
    SELECT min(e.at) AS at FROM room_task_events e
    WHERE e.room = t.room AND e.task_id = t.task_id
      AND e.kind = ANY(:kinds) AND e.agent <> :dispatcher) c ON true
WHERE t.room = :room AND t.created_at >= :since AND t.created_at < :until
  AND coalesce(t.project, '') <> 'Sandbox'
""")


def _seconds(value: object) -> float | None:
    return None if value is None else max(0.0, float(value))


async def capture_latencies(s: AsyncSession, *, room: str, since: datetime, until: datetime,
                            dispatcher_agent: str,
                            ) -> tuple[list[float | None], list[float | None]]:
    """(от создания задачи, от получения источником) — по задаче окна."""
    rows = (await s.execute(_SQL, {"kinds": list(CAPTURE_KINDS), "dispatcher": dispatcher_agent,
                                   "room": room, "since": since, "until": until})).all()
    return [_seconds(r.latency) for r in rows], [_seconds(r.full_latency) for r in rows]
