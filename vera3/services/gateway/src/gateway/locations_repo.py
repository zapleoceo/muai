"""SQL для gateway.locations."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_locations import DeviceLocationRow, DeviceTokenRow


class SqlLocationStore:
    async def get_device(self, device_id: str) -> dict[str, Any] | None:
        async with get_session() as s:
            row = await s.get(DeviceTokenRow, device_id)
            if row is None:
                return None
            return {"device_id": row.device_id, "token_sha256": row.token_sha256,
                    "enabled": row.enabled, "revoked_at": row.revoked_at}

    async def create_device(self, device_id: str, kind: str, label: str | None,
                            token_sha256: str) -> bool:
        async with get_session() as s:
            stmt = (pg_insert(DeviceTokenRow)
                    .values(device_id=device_id, kind=kind, label=label,
                            token_sha256=token_sha256, enabled=False)
                    .on_conflict_do_nothing(index_elements=["device_id"])
                    .returning(DeviceTokenRow.device_id))
            return (await s.execute(stmt)).scalar_one_or_none() is not None

    async def add_point(self, device_id: str, ts: datetime, lat: float, lon: float,
                        acc_m: float | None) -> bool:
        async with get_session() as s:
            stmt = (pg_insert(DeviceLocationRow)
                    .values(device_id=device_id, ts=ts, lat=lat, lon=lon, acc_m=acc_m)
                    .on_conflict_do_nothing(index_elements=["device_id", "ts"])
                    .returning(DeviceLocationRow.device_id))
            return (await s.execute(stmt)).scalar_one_or_none() is not None

    async def set_enabled(self, device_id: str, enabled: bool) -> bool:
        async with get_session() as s:
            res = await s.execute(update(DeviceTokenRow)
                                  .where(DeviceTokenRow.device_id == device_id)
                                  .values(enabled=enabled).returning(DeviceTokenRow.device_id))
            return res.scalar_one_or_none() is not None

    async def revoke(self, device_id: str) -> bool:
        async with get_session() as s:
            res = await s.execute(update(DeviceTokenRow)
                                  .where(DeviceTokenRow.device_id == device_id)
                                  .values(revoked_at=func.now(), enabled=False)
                                  .returning(DeviceTokenRow.device_id))
            return res.scalar_one_or_none() is not None

    async def delete_points(self, device_id: str) -> int:
        async with get_session() as s:
            res = await s.execute(delete(DeviceLocationRow)
                                  .where(DeviceLocationRow.device_id == device_id))
            return res.rowcount or 0

    async def purge_expired(self, now: datetime) -> int:
        async with get_session() as s:
            days = {d: n for d, n in (await s.execute(
                select(DeviceTokenRow.device_id, DeviceTokenRow.retention_days))).all()}
            total = 0
            for device_id, n in days.items():
                res = await s.execute(delete(DeviceLocationRow).where(
                    DeviceLocationRow.device_id == device_id,
                    DeviceLocationRow.ts < now - timedelta(days=n)))
                total += res.rowcount or 0
            return total
