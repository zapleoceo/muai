"""Record executor quota reset times in the registry journal."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.office.registry.registry_repo import add_event

QUOTA_PAUSE = "quota_pause"
Pauses = tuple[tuple[datetime, datetime], ...]


def record_quota_pause(s: AsyncSession, executor_id: str, at: datetime, until: datetime) -> None:
    """at и until — UTC без зоны, как всё время в базе."""
    add_event(s, executor_id, QUOTA_PAUSE, at, {"until": until.isoformat()})
