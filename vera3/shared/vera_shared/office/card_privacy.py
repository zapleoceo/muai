"""Who may read the text of a private card in Room. The owner's dashboard and the server's own readers do not ask here."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import common_pool, pm_access, pm_models
from vera_shared.office.card_sources import INCOMING
from vera_shared.room.lease_instances import resolve_instance
from vera_shared.timeutil import utc_naive_now


def closed(task: Task) -> bool:
    """Personal and family cards, and incoming cards without proof. There is no proof yet, so every incoming card."""
    return pm_models.private_project(task.project) or task.task_id.startswith(INCOMING)


async def _named(db: AsyncSession, task: Task, principal: str, session: str | None) -> bool:
    """The responsible session itself. The name alone is not enough: any account can register one."""
    if not session or session != task.responsible:
        return False
    if await pm_models.owner_assigned(db, task):
        return common_pool.DIRECTORY.get(session, principal) == principal or common_pool.in_directory(principal, session)
    if not pm_models.private_project(task.project) and common_pool.in_directory(principal, session):
        return True
    body = Item.body
    return bool(await db.scalar(select(Item.id).where(
        Item.kind == "inbox_delivery", body["room"].as_string() == task.room,
        body["task"].as_string() == task.task_id, body["state"].as_string() == "sent",
        body["target"].as_string() == session, body["recipient"].as_string() == principal).limit(1)))


async def _granted(db: AsyncSession, task: Task, principal: str, session: str | None, instance_id: str | None,
                   now: datetime) -> bool:
    names = await common_pool.granted(db, task.project) if instance_id else []
    if not names or pm_models.private_project(task.project) and not pm_models.private_recipient(
            principal, session, configured=True):
        return False
    for name in names:
        if not await pm_access.can_execute(db, name, instance_id, now, trusted=True):
            return False
    return True


async def sealed(room: str, principal: str, instance: str | None, task_ids: Iterable[str | None]) -> set[str]:
    """Cards from this list whose text the caller must not see.

    The session name comes from the verified instance, never from an argument of the call."""
    ids = {ident for ident in task_ids if ident}
    if not ids:
        return set()
    now = utc_naive_now()
    async with get_session() as db:
        tasks = list(await db.scalars(select(Task).where(Task.room == room, Task.task_id.in_(ids))))
        # A message can outlive its card or name it before it exists.
        hidden = {ident for ident in ids - {task.task_id for task in tasks} if ident.startswith(INCOMING)}
        private = [task for task in tasks if closed(task)]
        if not private and not hidden:
            return set()
        identity = await resolve_instance(db, principal, instance)
        inst = await db.get(Instance, identity.instance_id) if identity else None
        ident = inst.instance_id if inst else None
        session = (inst.client_info or {}).get("session") if inst else None
        if pm_models.private_recipient(principal, session, configured=False):
            return set()
        grants: dict[str | None, bool] = {}
        for task in private:
            if common_pool.holds(task, principal, session, ident, now) or await _named(db, task, principal, session):
                continue
            if task.project not in grants:
                grants[task.project] = await _granted(db, task, principal, session, ident, now)
            if not grants[task.project]:
                hidden.add(task.task_id)
    return hidden