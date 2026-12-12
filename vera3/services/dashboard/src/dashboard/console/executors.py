"""Кто работает сейчас: живые аренды и экземпляры из БД, реестр и квоты — из порта E1."""
from __future__ import annotations

from datetime import timedelta

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

from dashboard.console import repo
from dashboard.console.contracts import ExecutorsView, InstanceView, LeaseHolderView
from dashboard.console.ports import ExecutorRegistry

INSTANCE_WINDOW = timedelta(hours=24)


def _group(rows: list[RoomTaskRow]) -> list[LeaseHolderView]:
    groups: dict[tuple[str, str | None], LeaseHolderView] = {}
    for row in rows:
        key = (row.lease_holder, row.holder_session)
        view = groups.get(key)
        if view is None:
            groups[key] = LeaseHolderView(
                agent=row.lease_holder, session=row.holder_session,
                account=row.holder_account, tasks=[row.task_id], lease_until=row.lease_until)
        else:
            view.tasks.append(row.task_id)
            view.lease_until = max(view.lease_until, row.lease_until)
    return list(groups.values())


async def executors_view(registry: ExecutorRegistry) -> ExecutorsView:
    now = utc_naive_now()
    async with get_session() as s:
        leases = _group(await repo.live_leases(s, now))
        instances = [InstanceView(
            instance_id=i.instance_id, principal=i.principal, label=i.label, epoch=i.epoch,
            seen_age_s=max(int((now - i.last_seen_at).total_seconds()), 0))
            for i in await repo.recent_instances(s, now - INSTANCE_WINDOW)]
    return ExecutorsView(holders=leases, instances=instances,
                         registry=await registry.snapshot())
