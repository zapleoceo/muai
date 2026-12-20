"""Re-arm a returned task under its original 087 key. Never re-run input classification."""

from __future__ import annotations

from sqlalchemy import String, cast, func, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.room.review_guard import review_condition
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.inbox import delivery, history_scope, jobs
from dashboard.console.studio_team import repo

PAGE = 16
RETURNED = ("accepted", "protected", "reassigned")


async def _resume(room: str, task_id: str, event_id: int) -> bool:
    async with get_session() as db:
        cfg = await repo.get_body(db, "inbox", "config", lock=False)
        if not cfg or not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused"):
            return False
        # Same lock order as deliver(). A concurrent recovery of a missing 087 row must
        # re-read the key after obtaining the task lock, before it can insert.
        key = (jobs.DELIVERY, str(event_id))
        job = await db.get(Item, key, with_for_update=True)
        task = await db.get(Task, (room, task_id), with_for_update={"skip_locked": True})
        if not task or not task.auto_pickup or area_of(task, load_rules()) != PERSONAL:
            return False
        if history_scope.protected_facts({"project": task.project}):
            return False
        refs = {str(ref.get("ref")) for ref in task.refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"}
        if task_id.startswith("vera-inbox-"):
            refs.add(task_id.removeprefix("vera-inbox-"))
        if refs:
            ids = [int(ref) for ref in refs if ref.isdecimal() and len(ref) < 20 and int(ref) < 2**63]
            if len(ids) != len(refs) or await history_scope.excluded(db, ids):
                return False
        if not job:
            job = await db.get(Item, key)
        if job:
            body = job.body
            if (body.get("state") not in RETURNED or body.get("due") or body.get("fence")
                    or (body.get("room"), body.get("task")) != (room, task_id)):
                return False
        if not await delivery._safe(db, task):
            return False
        if not job:
            job = Item(kind=key[0], id=key[1], body={})
            db.add(job)
        # Attempts n, n+1 and n+2 belong to the old delivery. Reusing a message ID
        # would silently deduplicate the new pickup against the previous executor.
        job.body = {"id": key[1], "room": room, "task": task_id, "at": jobs.stamp(task.created_at),
                    "attempt": job.body.get("attempt", 0) + 3}
        jobs.finish(job, "queued", due=utc_naive_now())
        return True


async def recover_deliveries(after: str = "") -> str:
    """Bounded keyset sweep. A protected first page must not starve later tasks."""
    room = office_room()
    created = select(func.min(Event.id)).where(
        Event.room == Task.room, Event.task_id == Task.task_id, Event.kind == "created",
    ).correlate(Task).scalar_subquery()
    async with get_session() as db:
        rows = (await db.execute(
            select(Task.task_id, created).outerjoin(
                Item, (Item.kind == jobs.DELIVERY) & (Item.id == cast(created, String))
            ).where(Task.room == room, Task.task_id > after, Task.status == "open",
                    Task.auto_pickup.is_(True), Task.lease_holder.is_(None),
                    Task.waiting_until.is_(None), Task.pending_handoff_to.is_(None),
                    Task.recovery_hold.is_(False), ~review_condition(), created.is_not(None),
                    or_(Item.id.is_(None), Item.body["state"].as_string().in_(RETURNED)))
            .order_by(Task.task_id).limit(PAGE)
        )).all()
    for task_id, ident in rows:
        await _resume(room, task_id, ident)
    return rows[-1][0] if len(rows) == PAGE else ""
