"""After the task lock is released, a canary card that nobody took gets a new v2 offer to ranked executors."""

from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.delivery import delivery_safety
from vera_shared.office import pm_owner_choice
from vera_shared.office.dispatch import live, offers_repo
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatch.shadow import decide_bounded
from vera_shared.office.dispatch.shadow_repo import START_EPOCH
from vera_shared.office.dispatch.wiring import shadow_router
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext
from vera_shared.office.registry.directory import PgExecutorDirectory
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.timeutil import utc_naive_now


async def _recover_offer(room: str, task_id: str) -> None:
    async with get_session() as db:
        task = await db.get(Task, (room, task_id))
        if not task or not is_canary(task.project):
            return
        project, updated_at = task.project, task.updated_at
        epoch = await offers_repo.dispatch_epoch(db, room, task_id, create=False)
    router = shadow_router(room=room, directory=PgExecutorDirectory(PgProjectAccess(room)))
    context = RouteContext(room, task_id, project, DEFAULT_TASK_TYPE, (epoch or START_EPOCH) + 1)
    result = await decide_bounded(router, context, utc_naive_now())
    if result.reason != "ranked":
        return
    async with get_session() as db:
        task = await db.get(Task, (room, task_id), with_for_update=True)
        if not task or task.updated_at != updated_at or not await delivery_safety._safe(db, task):
            return
        if task.responsible == pm_owner_choice.PM_WAITING_ASSIGNEE:
            from vera_shared.inbox.delivery.pm_canary import offer_waiting

            if not await offer_waiting(db, task, epoch, result.executor_ids):
                await db.rollback()  # no PM binding unless the same transaction issued its offer
            return
        await live.reopen_offer(db, task, utc_naive_now(), previous_epoch=epoch,
                                ranked=result.executor_ids)
