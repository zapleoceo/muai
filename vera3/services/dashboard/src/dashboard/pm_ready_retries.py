"""Retry a failed PM selection once per supervision pass, independent of reminder backoff."""

import asyncio

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.inbox import jobs
from vera_shared.office import pm_owner_choice as pm

from dashboard import pm_sweep
from dashboard.console.inbox import delivery_recovery


async def waiting(db: AsyncSession, room: str, automatic: set[str]) -> dict[str, int]:
    """Use the original creation ticket only. The locked path verifies the current policy again."""
    if not automatic:
        return {}
    created = (select(Event.task_id, func.min(Event.id).label("ident"))
               .where(Event.room == room, Event.kind == "created", Event.task_id.in_(automatic))
               .group_by(Event.task_id).subquery())
    brief = aliased(Item)
    query = (select(created.c.task_id, created.c.ident)
             .outerjoin(Item, (Item.kind == jobs.DELIVERY) & (Item.id == cast(created.c.ident, String)))
             .join(brief, (brief.kind == "office_pm") & (brief.id == created.c.task_id))
             .where(or_(Item.body["state"].as_string().in_(delivery_recovery.PM_WAITING),
                        and_(brief.body["room_event_id"].as_integer() > 0,
                             or_(Item.id.is_(None), Item.body["state"].as_string() == "queued"))),
                    brief.body["state"].as_string() == "ready",
                    brief.body["stage"].as_string().in_((pm.CHOOSING, pm.ISSUED)))
             .order_by(Item.body["pm_recheck"]["at"].as_string().asc().nulls_first(), created.c.ident))
    return dict((await db.execute(query)).all())


async def run(room: str, tickets: dict[str, int], checked: list[str], attempted: set[str]) -> None:
    for key in pm_sweep.rotate("retry_ready", list(tickets)):
        ident = tickets[key]
        attempted.add(key)
        try:
            async with asyncio.timeout(2):
                if await delivery_recovery._resume(room, key, ident, dispatch=True, pm_retry=True):
                    checked.append(key)
        except Exception as exc:
            delivery_recovery.log.warning("PM selection deferred event=%s error=%s", ident, type(exc).__name__)
