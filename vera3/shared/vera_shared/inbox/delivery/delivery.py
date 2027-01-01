"""Delivery to Room is durable. One step of a ticket under its task lock chooses the next action."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs, live_dispatcher
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.delivery import (
    assignment,
    coordinator,
    delivery_accept,
    delivery_hold,
    delivery_issue,
    delivery_pm,
    delivery_reoffer,
    delivery_reroute,
    delivery_safety,
    delivery_wait,
    selection,
)
from vera_shared.office import (
    common_pool,
    device_route,
    fitness,
    pm_access,
    pm_owner_choice,
)
from vera_shared.office.areas import area_of, load_rules
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatcher_names import DISPATCHERS, SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.personal import is_personal
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now


async def _advance(db: AsyncSession, item: Item, task: Task, now: datetime, *,
                   server_dispatcher: bool = False) -> bool:
    details = item.body
    origin = datetime.fromisoformat(details["at"])
    if task.status in FINAL_STATUSES:
        jobs.finish(item, task.status)
        return False
    recipient = details.get("recipient") if details.get("target") == task.responsible else None
    if proof := await delivery_accept._accepted(db, task, now, recipient=recipient):
        jobs.finish(
            item,
            "accepted",
            accepted_at=jobs.stamp(now),
            accepted_ms=jobs.elapsed(origin, now),
            **proof,
        )
        return False
    await delivery_reroute._warn_owner(db, item, task, now)
    if is_self_pickup(task.project):
        # Executors take the card from the queue themselves. "protected" lets a rollback re-arm the ticket.
        jobs.finish(item, "protected")
        return False
    if not await delivery_safety._safe(db, task):
        jobs.finish(item, "protected")
        return False
    # Never race an active office_accept offer with a second delivery.
    if await db.scalar(select(Offer.offer_id).where(
            Offer.room == task.room, Offer.task_id == task.task_id,
            Offer.state == "sent", Offer.expires_at > now).limit(1)):
        jobs.finish(item, "offered", due=now + delivery_issue.CHECK)
        return False
    if machine := await device_route.requested_machine(db, task):
        from vera_shared.inbox.delivery.device_delivery import deliver_device
        await deliver_device(db, item, task, now, machine)
        return False
    policy = await pm_owner_choice.policy_for(db, task)
    if policy and "access_required" in policy:
        return await delivery_pm._deliver_pm(db, item, task, now, policy)
    if policy and not policy.get("manual"):
        rerouted = await delivery_reroute._reroute(db, item, task, now, policy)
        if rerouted is not None:
            return rerouted
    # Server_Dispatcher is a queue, also for a card PM led while it was stopped. A ticket keeps its checks and ACK clock.
    automatic = not policy and task.auto_pickup and not await pm_owner_choice.owner_assigned(db, task)
    if automatic and task.responsible == pm_owner_choice.PM_WAITING_ASSIGNEE:
        task.responsible = SERVER_DISPATCHER
    private = is_personal(task)
    grant = bool(automatic and await pm_access.configured(db, task.project))
    addressed = bool(recipient and details.get("sent_at") and details.get("deadline"))
    withdrawn = automatic and addressed and await delivery_hold._withdrawn(db, task, details)
    # Named requests need a matching passport. Waiting tickets follow pickup backoff.
    chosen, misfit = None, False
    if (automatic and not addressed and task.responsible and task.responsible not in DISPATCHERS
            and (needs := await fitness.card_needs(db, task))):
        chosen = await assignment.assignee(db, task, now, needs)
        misfit = (not chosen.ready or details["state"] == "waiting_executor" if chosen
                  else await delivery_reroute._unfit_name(db, task, needs, now))
    # A named executor without enough quota does not get the card: another one is looked for.
    if (automatic and not addressed and task.responsible and task.responsible not in DISPATCHERS
            and await selection.name_short(db, task.responsible, now)):
        misfit = True
    if (automatic and not task.responsible and not server_dispatcher
            and (await coordinator.choose(db, now, selection.PM)).owner not in delivery_issue.PRINCIPALS):
        task.responsible = SERVER_DISPATCHER
    server_routing = automatic and (server_dispatcher or private or grant or withdrawn or misfit
                                    or task.responsible == SERVER_DISPATCHER)
    if server_routing and not server_dispatcher and (await live_dispatcher.read_state(db))["owner_paused"]:
        jobs.finish(item, details["state"], due=now + timedelta(seconds=30))
        return False
    if (server_routing and details.get("escalated_at") and not private and is_canary(task.project)
            and task.responsible not in DISPATCHERS):
        # An existing escalation stays with the v2 offers. _recover_offer picks the next executor.
        jobs.finish(item, "escalated", due=now + timedelta(seconds=30))
        return True
    if server_routing and (not task.responsible or task.responsible in DISPATCHERS or withdrawn or misfit
                           or private and not addressed):
        if await delivery_reroute._retry_automatic(db, item, task, now, server_routing=True):
            return False
        return await delivery_wait._wait_with_server(db, item, task, now)
    previous_target = details.get("target")
    target_changed = previous_target != task.responsible and (
        previous_target is not None or details.get("escalated_at")
    )
    # Also for a card PM or the owner addressed: it keeps the name and waits for the window to reset.
    if ((target_changed or "sent_at" not in details) and task.responsible
            and await selection.name_short(db, task.responsible, now)):
        # The ticket keeps the old target, so the changed one is still asked once it has quota again.
        jobs.finish(item, "waiting_executor", due=now + timedelta(seconds=30),
                    reason=f"У {task.responsible} остаток лимита меньше порога: карточка ждёт.")
        return False
    if target_changed and task.responsible in delivery_issue.PRINCIPALS:
        # Keep distinct message IDs for the new request and its deadline escalation.
        attempt = details.get("attempt", 0) + 3
        await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
        recipient = await delivery_issue.issue(db, task, attempt, recipient=chosen.principal if chosen else None)
        task.next_checkpoint_at = now + delivery_issue.ACK
        await delivery_issue._record_sent(db, item, task, now, attempt, recipient=recipient, chosen=chosen)
        return False
    if not task.responsible:
        if not task.auto_pickup:
            jobs.finish(item, "manual")
            return False
        task.responsible = (await coordinator.choose(db, now, selection.PM)).owner or SERVER_DISPATCHER
    if details.get("escalated_at"):
        if not policy and await delivery_reroute._retry_automatic(db, item, task, now, server_routing=server_routing):
            return False
        if server_routing:
            return await delivery_wait._wait_with_server(db, item, task, now)
        state = "escalated" if details["state"] == "offered" else details["state"]
        jobs.finish(item, state, due=now + timedelta(seconds=30))
        return task.auto_pickup and is_canary(task.project)
    if task.responsible not in delivery_issue.PRINCIPALS and not (recipient and details.get("sent_at")):
        if server_routing:
            if await delivery_reroute._retry_automatic(db, item, task, now, server_routing=True):
                return False
            return await delivery_wait._wait_with_server(db, item, task, now)
        await delivery_issue.issue(db, task, details.get("attempt", 0) + 2, reserve=True)
        jobs.finish(
            item, "unroutable", target=task.responsible, due=now + timedelta(seconds=30),
            escalated_at=jobs.stamp(now),
        )
        return False
    if "sent_at" not in details:
        # The route handler may have sent the request to an earlier assignee.
        attempt = details.get("attempt", 0)
        request = selection.pickup_request(task.room, task.task_id, task.responsible, "", attempt=attempt)
        recipient = await db.scalar(select(Message.to_agent).where(
            Message.room == task.room, Message.message_id == request["message_id"]))
        if recipient and not common_pool.in_directory(recipient, task.responsible):
            recipient, attempt = None, attempt + 3
        recipient = recipient or await delivery_issue.issue(
            db, task, attempt, recipient=chosen.principal if chosen else None)
        await delivery_issue._record_sent(db, item, task, now, attempt, recipient=recipient, chosen=chosen)
        return False
    deadline = datetime.fromisoformat(details["deadline"])
    if now < deadline:
        jobs.finish(item, details["state"], due=min(deadline, now + delivery_issue.CHECK))
    elif (not policy and await delivery_reroute._retry_automatic(db, item, task, now, server_routing=server_routing)
          or await delivery_hold._hold(db, item, task, now, details)):
        return False
    elif server_routing:
        return await delivery_wait._wait_with_server(db, item, task, now)
    else:
        await delivery_issue.issue(db, task, details.get("attempt", 0) + 2, reserve=True)
        jobs.finish(
            item, "escalated", due=now + timedelta(seconds=30), escalated_at=jobs.stamp(now)
        )
    return False


async def deliver(ticket: Row, *, server_dispatcher: bool = False) -> None:
    async with get_session() as db:
        item = await jobs.held(db, jobs.DELIVERY, ticket)
        if not item:
            return
        task = await db.get(Task, (ticket["room"], ticket["task"]), with_for_update=True)
        if not task or task.room != office_room() or area_of(task, load_rules()) != "personal":
            jobs.finish(item, "excluded")
            return
        recover = await _advance(db, item, task, utc_naive_now(), server_dispatcher=server_dispatcher)
        room, task_id = task.room, task.task_id
    if recover:
        await delivery_reoffer._recover_offer(room, task_id)
