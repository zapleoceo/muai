"""Кто работает сейчас: живые аренды и экземпляры из БД, реестр и квоты — из порта E1."""
from __future__ import annotations

from datetime import timedelta

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

from dashboard.console import overview_repo, repo
from dashboard.console.contracts import ExecutorsView, InstanceView, LeaseHolderView
from dashboard.console.ports import ExecutorRegistry
from dashboard.console.writer_kind import KIND_WINDOW, is_executor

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
        kinds = await overview_repo.writer_kinds(s, now - KIND_WINDOW)
        leases = _group([r for r, _ in await repo.live_leases(s, now)
                         if is_executor(r.lease_holder, kinds.get(r.lease_holder))])
        instances = [InstanceView(
            instance_id=i.instance_id, principal=i.principal, label=i.label, epoch=i.epoch,
            seen_age_s=max(int((now - i.last_seen_at).total_seconds()), 0))
            for i in await repo.recent_instances(s, now - INSTANCE_WINDOW)]
    return ExecutorsView(holders=leases, instances=instances,
                         registry=await registry.snapshot())
