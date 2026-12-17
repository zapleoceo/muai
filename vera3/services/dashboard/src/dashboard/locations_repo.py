"""SQL страницы `/locations`: последняя точка каждого устройства и точки за сутки."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_locations import DeviceLocationRow, DeviceTokenRow


async def device_rows() -> list[dict[str, Any]]:
    async with get_session() as s:
        devs = (await s.execute(select(DeviceTokenRow).order_by(DeviceTokenRow.device_id))).scalars().all()
        out = []
        for d in devs:
            last = (await s.execute(
                select(DeviceLocationRow).where(DeviceLocationRow.device_id == d.device_id)
                .order_by(DeviceLocationRow.ts.desc()).limit(1))).scalar_one_or_none()
            out.append({"device_id": d.device_id, "kind": d.kind, "label": d.label,
                        "enabled": d.enabled, "revoked": d.revoked_at is not None,
                        "last": None if last is None else (last.ts, last.lat, last.lon, last.acc_m)})
        return out


async def day_points(device_id: str, now: datetime) -> list[tuple[datetime, float, float]]:
    async with get_session() as s:
        rows = (await s.execute(
            select(DeviceLocationRow.ts, DeviceLocationRow.lat, DeviceLocationRow.lon)
            .where(DeviceLocationRow.device_id == device_id,
                   DeviceLocationRow.ts >= now - timedelta(days=1))
            .order_by(DeviceLocationRow.ts))).all()
        return [(r[0], r[1], r[2]) for r in rows]
