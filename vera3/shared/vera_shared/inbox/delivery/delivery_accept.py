"""Only a live, matching lease or an accepted offer of the same fence confirms receipt."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.delivery import delivery_issue, delivery_safety
from vera_shared.office import common_pool, device_route, fitness, pm_owner_choice


async def _accepted(db: AsyncSession, task: Task, now: datetime,
                    *, recipient: str | None = None) -> Row | None:
    if not task.lease_holder or not task.lease_until or task.lease_until <= now:
        return None
    if machine := await device_route.requested_machine(db, task):
        binding = await device_route.current_binding(db, task)
        # A lease taken before the card became bound has no binding of its own and is proven as usual.
        if binding and binding.get("fence") == task.fencing_token - 1:
            if (binding["device_route"] == machine and task.holder_instance
                    and task.holder_instance == binding.get("instance") and task.holder_epoch == binding.get("epoch")
                    and task.lease_holder == binding.get("recipient")
                    and task.holder_session == task.responsible == binding.get("responsible")):
                return {"via": "lease"}
            return None
    event = await db.scalar(
        select(Event)
        .where(
            Event.room == task.room,
            Event.task_id == task.task_id,
            Event.kind == "offer_accepted",
            Event.fencing_token == task.fencing_token,
        )
        .limit(1)
    )
    if event:
        data = event.data or {}
        offer = await db.get(Offer, data.get("offer_id")) if data.get("offer_id") else None
        if (
            offer
            and offer.room == task.room
            and offer.task_id == task.task_id
            and offer.executor_id == task.holder_instance
            and offer.state == "accepted"
            and offer.offer_epoch == data.get("offer_epoch")
            and offer.accepted_fencing == task.fencing_token
        ):
            return {
                "via": "office_accept",
                "offer_id": offer.offer_id,
                "offer_epoch": offer.offer_epoch,
            }
        return None
    target = task.responsible
    if target and target not in delivery_issue.PRINCIPALS and target == recipient == task.lease_holder:
        # The card was addressed to the whole account. Any of its live sessions that suits the card may take it.
        inst = await db.get(Instance, task.holder_instance) if task.holder_instance else None
        if (task.holder_instance and (not inst or inst.epoch != task.holder_epoch or inst.principal != recipient)
                or await fitness.withheld(db, task, task.holder_instance)):
            return None
        return await delivery_safety._lease_proof(db, task)
    if target and (task.holder_session or task.lease_holder) == target:
        policy = await pm_owner_choice.policy_for(db, task)
        principal = (policy["executor_principal"] if policy and policy.get("executor_principal")
                     and policy.get("responsible") == target
                     else recipient or delivery_issue.PRINCIPALS.get(target, target))
        if task.lease_holder == principal or target == "DOT" and common_pool.in_directory(task.lease_holder, target):
            return await delivery_safety._lease_proof(db, task)
    return None
