"""Delivery to Room is durable. Only a live, matching lease confirms receipt."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import live_dispatcher
from vera_shared.office import common_pool, device_route, pm_access, pm_models
from vera_shared.office.dispatch import live, offers_repo
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatch.shadow import decide_bounded
from vera_shared.office.dispatch.shadow_repo import START_EPOCH
from vera_shared.office.dispatch.wiring import shadow_router
from vera_shared.office.dispatcher_names import (
    DISPATCHER,
    DISPATCHERS,
    SERVER_DISPATCHER,
)
from vera_shared.office.intake_common import office_room
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext
from vera_shared.office.registry.directory import PgExecutorDirectory
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.routing import policy_repo
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.messages import add_message
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox import (
    coordinator,
    jobs,
    pickup_backoff,
    pool_limits,
    selection,
)
from dashboard.console.inbox.policy import Row
from dashboard.pm_recovery import recover as recover_wait

ACK = timedelta(seconds=120)
CHECK = timedelta(seconds=3)
PRINCIPALS = dict(common_pool.DIRECTORY)


async def issue(db: AsyncSession, task: Task, attempt: int, *, reserve: bool = False, recipient: str | None = None) -> None:
    target = task.responsible
    if reserve:
        target, _ = await coordinator.choose(db, utc_naive_now(), DISPATCHER)
    if not target or not recipient and target not in PRINCIPALS:
        raise ValueError("unknown delivery route")
    payload = selection.pickup_request(
        task.room, task.task_id, target, recipient or PRINCIPALS[target], attempt=attempt, reserve=reserve
    )
    await add_message(db, **payload)


async def _safe(db: AsyncSession, task: Task, *, known_intake_wait: bool = False) -> bool:
    now = utc_naive_now()
    due = bool(task.auto_pickup and task.waiting_until and task.waiting_until <= now
               and not task.waiting_decision_owner)
    if (
        task.status != "open"
        or task.lease_holder
        or task.pending_handoff_to
        or (task.waiting_reason and not known_intake_wait and not due)
        or (task.waiting_until and not due)
        or task.waiting_decision_owner
        or task.recovery_hold
        or _unconfirmed_voice(task.refs)
        or await attestation_for(db, task.room, task.task_id)
    ):
        return False
    if await check_new_lease(db, task, utc_naive_now(), agent="vera", via="next") or await under_review(db, task):
        return False
    deps = set(task.depends_on)
    if deps:
        done = await db.scalars(
            select(Task.task_id).where(
                Task.room == task.room, Task.task_id.in_(deps), Task.status == "done"
            )
        )
        if set(done) != deps:
            return False
    if due:
        if await pm_models.owner_assigned(db, task) or any(
                isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ()):
            return False
        label = (await attention_map(db, [task], now))[task.room, task.task_id]
        return bool(await recover_wait(db, task, label, now))
    return True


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
    if target and (task.holder_session or task.lease_holder) == target:
        policy = await pm_models.policy_for(db, task)
        principal = (policy["executor_principal"] if policy and policy.get("executor_principal")
                     and policy.get("responsible") == target else recipient or PRINCIPALS.get(target, target))
        if task.lease_holder == principal or (target == "DOT" and task.lease_holder == "dot"):
            return {"via": "lease"}
    return None


async def _record_sent(db: AsyncSession, item: Item, task: Task, now: datetime, attempt: int,
                       *, recipient: str | None = None, verify_access: bool = False,
                       pool: Row | None = None) -> None:
    deadline = now + ACK
    if not task.next_checkpoint_at or task.next_checkpoint_at > deadline:
        task.next_checkpoint_at = deadline
    await record_event(
        db, room=task.room, task_id=task.task_id, kind="metadata_updated",
        agent="office_dashboard", source_kind="service",
        data={"responsible": task.responsible, "next_checkpoint_at": task.next_checkpoint_at.isoformat(),
              **({"pool": pool} if pool else {})},
    )
    dropped = {"escalated_at", "reason", "pool", pickup_backoff.EXHAUSTED}
    item.body = {key: value for key, value in item.body.items() if key not in dropped} | ({"pool": pool} if pool else {})
    jobs.finish(
        item, "sent", target=task.responsible, due=now + CHECK,
        recipient=recipient or PRINCIPALS.get(task.responsible),
        verify_access=verify_access,
        sent_at=jobs.stamp(now), attempt=attempt,
        delivery_ms=jobs.elapsed(datetime.fromisoformat(item.body["at"]), now),
        deadline=jobs.stamp(deadline),
    )


async def issue_initial_pm(db: AsyncSession, task: Task, recipient: str, now: datetime,
                           *, pool: Row | None = None) -> None:
    """Reserve the slot in the same transaction as the first addressed PM request."""
    await issue(db, task, 0, recipient=recipient)
    item = await db.scalar(select(Item).where(
        Item.kind == jobs.DELIVERY, Item.body["room"].as_string() == task.room,
        Item.body["task"].as_string() == task.task_id, Item.body["state"].as_string() == "queued",
    ).order_by(Item.id).limit(1))
    if item:
        await _record_sent(db, item, task, now, 0, recipient=recipient,
                           pool=pool if task.responsible not in PRINCIPALS else None)


async def _pooled(db: AsyncSession, task: Task) -> Row | None:
    return None if task.owner else await common_pool.evidence(db, task.project, task.task_id)


async def _withdrawn(db: AsyncSession, task: Task, ticket: Row, *, configured: bool) -> bool:
    """A corrected project, lost evidence or a new grant ends a request that only the old state allowed."""
    if pm_models.private_project(task.project):
        return not pm_models.private_recipient(ticket.get("recipient") or "", task.responsible, configured=configured)
    return bool(ticket.get("pool")) and (
        await common_pool.card_closed(db, task) or not await _pooled(db, task))


async def _deliver_pm(db, item, task, now, policy):
    """Recheck project access and presence under the task lock before every new delivery."""
    details = item.body
    if policy.get("manual") and (chosen := await pickup_backoff.assigned_at(db, task)):
        details = pickup_backoff.forget(details, task.responsible, chosen)
    renewed = "deadline" in item.body and "deadline" not in details
    configured = await pm_access.configured(db, task.project)
    private = pm_models.private_project(task.project)
    busy: set[str] = set()
    pool = None if policy.get("manual") else await _pooled(db, task)
    routes = await selection.pm_routes(
        db, now, task.project, policy["title"] + " " + policy["goal"],
        access_required=policy["access_required"] or configured or private,
        private_pool=private and not configured, skip_task=task.task_id, manual=policy.get("manual"),
        common_pool=bool(pool) and not await common_pool.card_closed(db, task), busy=busy)
    target = task.responsible
    deadline = datetime.fromisoformat(details["deadline"]) if details.get("deadline") else None
    missed = {
        label: datetime.fromisoformat(at)
        for label, at in details.get("unanswered_at", {}).items()
    }
    for label in details.get("unanswered", ()):
        missed.setdefault(label, deadline or datetime.fromisoformat(details["at"]))
    current = routes.get(target)
    unchanged = (current and not renewed and policy.get("responsible") == target
                 and current.principal == policy.get("executor_principal"))
    automatic = task.auto_pickup and not policy.get("manual")
    if (deadline and now >= deadline and target and target not in DISPATCHERS
            and (unchanged and details["state"] != "waiting_model"
                 or automatic and target == details.get("target"))):
        missed[target] = deadline
        await pool_limits.missed(db, task, details, deadline)
    # A live session can miss one delivery while it is busy. Let new activity
    # after the missed deadline re-enable it once its growing cooldown has elapsed.
    backoff = await pickup_backoff.assess(db, task, details, missed, now, manual=not automatic)
    exhausted = pickup_backoff.unavailable(backoff, busy)
    details = item.body = {**details, pickup_backoff.MISSES: backoff.misses}
    missed = {
        label: at for label, at in (missed | backoff.blocked).items()
        if label in backoff.blocked or label not in routes or not routes[label].seen_at
        or routes[label].seen_at <= at
    }
    expired = set(missed)
    retry_context = {"unanswered": sorted(expired),
                     "unanswered_at": {label: jobs.stamp(at) for label, at in missed.items()}}
    if unchanged and target not in expired and details["state"] != "waiting_model":
        if not deadline:
            attempt = details.get("attempt", 0)
            if attempt:
                await issue(db, task, attempt, recipient=current.principal)
            await _record_sent(db, item, task, now, attempt, recipient=current.principal,
                               pool=pool if target not in PRINCIPALS else None)
        else:
            jobs.finish(item, "sent", due=min(deadline, now + CHECK))
        return False
    replacement = next((label for label in routes if label not in expired), None)
    if not replacement:
        recipient = details.get("recipient")
        if (automatic and details["state"] == "sent" and target and target not in DISPATCHERS
                and target == details.get("target") and deadline and now < deadline
                and recipient and recipient == policy.get("executor_principal")
                and not await _withdrawn(db, task, details, configured=configured)):
            # A brief loss of presence must not discard the outstanding pickup request.
            jobs.finish(item, "sent", due=min(deadline, now + CHECK))
            return False
        reason = (pm_models.waiting() if not policy.get("manual")
                  else "Назначенный владельцем исполнитель пока недоступен.")
        if exhausted:
            reason = pickup_backoff.reason(exhausted)
        if not policy.get("manual") and await common_pool.card_closed(db, task):
            reason += " " + common_pool.DEVICE
        if not policy.get("manual") and await common_pool.message_closed(db, task):
            reason += " " + common_pool.INCOMING
        if policy["access_required"]:
            reason += " Нужен действующий доступ к проекту."
        if automatic:
            if target != SERVER_DISPATCHER:
                task.responsible, task.updated_at = SERVER_DISPATCHER, now
                if deadline and task.next_checkpoint_at == deadline:
                    task.next_checkpoint_at = None
                pm = await db.get(Item, ("office_pm", task.task_id))
                pm.body = {**pm.body, "responsible": SERVER_DISPATCHER,
                           "executor_principal": None, "executor_model": None}
            if target != SERVER_DISPATCHER or exhausted and details.get("reason") != reason:
                await record_event(
                    db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                    agent="office_dashboard", source_kind="service", text=reason,
                    data={"responsible": SERVER_DISPATCHER, "delivery": "waiting_model"},
                )
            pending = {k: v for k, v in details.items() if k not in {"deadline", "sent_at", "recipient", "pool"}}
            item.body = await pickup_backoff.settle(
                db, task, {**pending, "target": SERVER_DISPATCHER}, exhausted)
        jobs.finish(item, "waiting_model", reason=reason, **retry_context,
                    due=now + timedelta(seconds=15))
        return automatic and is_canary(task.project)
    route = routes[replacement]
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    attempt = details.get("attempt", 0) + 3
    task.responsible = replacement
    task.updated_at = now
    task.next_checkpoint_at = now + ACK
    pm = await db.get(Item, ("office_pm", task.task_id))
    pm.body = {**pm.body, "responsible": replacement, "executor_principal": route.principal,
               "executor_model": route.model}
    await issue(db, task, attempt, recipient=route.principal)
    item.body = {k: v for k, v in details.items() if k != "reason"} | retry_context
    await _record_sent(db, item, task, now, attempt, recipient=route.principal,
                       pool=pool if replacement not in PRINCIPALS else None)
    return False


async def _reroute(db, item, task, now, policy) -> bool | None:
    """A changed passport or an unanswered offer must not lift PM requirements."""
    details = item.body
    known = await selection.declared_models(db, now)
    valid = task.responsible in known
    expired = details.get("deadline") and datetime.fromisoformat(details["deadline"]) <= now
    if valid and not expired and details["state"] != "waiting_model":
        return None
    target, principal, _ = await selection.select_executor(
        task.project, "tech", policy["title"] + " " + policy["goal"],
        require_profile=True, skip_task=task.task_id,
        exclude=[task.responsible] if expired and valid and not details.get("profile_lost") else [])
    if not principal or target not in known:
        if not valid:
            await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
        jobs.finish(item, "waiting_model", reason=pm_models.waiting(), profile_lost=not valid, due=now + timedelta(seconds=15))
        return task.auto_pickup and is_canary(task.project)
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    attempt = details.get("attempt", 0) + 3
    task.responsible = target
    task.updated_at = now
    task.next_checkpoint_at = now + ACK
    pm = await db.get(Item, ("office_pm", task.task_id))
    pm.body = {**policy, "responsible": target, "executor_model": known[target]}
    await issue(db, task, attempt)
    item.body = {k: v for k, v in item.body.items() if k not in ("reason", "profile_lost")}
    await _record_sent(db, item, task, now, attempt)
    return False


async def _retry_automatic(db, item, task, now, *, server_routing=False) -> bool:
    """Move an unanswered system assignment to a different available executor."""
    if not task.auto_pickup or not task.project or await pm_models.owner_assigned(db, task):
        return False
    details = item.body
    deadline = datetime.fromisoformat(details["deadline"]) if details.get("deadline") else None
    missed = {name: datetime.fromisoformat(at) for name, at in details.get("unanswered_at", {}).items()}
    for name in details.get("unanswered", ()):
        if name not in DISPATCHERS:
            missed.setdefault(name, deadline or datetime.fromisoformat(details["at"]))
    if (deadline and deadline <= now and task.responsible == details.get("target")
            and task.responsible and task.responsible not in DISPATCHERS):
        missed[task.responsible] = deadline
        await pool_limits.missed(db, task, details, deadline)

    goal = " ".join(part for part in (task.title, task.next_action) if part)
    profile = selection.inbox_profile(task)
    role = profile or selection.direct_role(goal)
    specialist = "Acer_Inbox" if profile in {"ops", "personal", "reply", "finance"} else None
    access_required = server_routing and await pm_access.configured(db, task.project)
    private_pool = server_routing and not access_required and pm_models.private_project(task.project)
    busy: set[str] = set()
    routes = (await selection.pm_routes(db, now, task.project, goal,
                                        access_required=True, skip_task=task.task_id,
                                        specialist=specialist, private_pool=private_pool, busy=busy)
              if access_required or private_pool else {})
    facts, backoff, pool = {}, None, None
    if server_routing:
        backoff = await pickup_backoff.assess(db, task, details, missed, now)
        missed = {name: at for name, at in (missed | backoff.blocked).items()
                  if name in backoff.blocked or (
                      access_required and (name not in routes or not routes[name].seen_at
                                           or routes[name].seen_at <= at))}
        facts = {pickup_backoff.MISSES: backoff.misses, pickup_backoff.EXHAUSTED: backoff.exhausted}
    item.body = {**details, **facts, "unanswered": sorted(missed),
                 "unanswered_at": {name: jobs.stamp(at) for name, at in missed.items()}}
    if access_required or private_pool:
        target = next((name for name in routes if name not in missed), None)
        recipient = routes[target].principal if target else None
    else:
        target, recipient, _ = await selection.select_executor(
            task.project, role, goal, exclude=missed, skip_task=task.task_id,
            require_profile=server_routing, inbox_specialist=bool(specialist), busy=busy)
        if (server_routing and not recipient and role == "tech"
                and (basis := await _pooled(db, task))):
            standby = {} if await common_pool.card_closed(db, task) else await selection.pm_routes(
                db, now, task.project, goal, access_required=True, skip_task=task.task_id, standby=True, busy=busy)
            for name, route in standby.items():
                if name not in missed:
                    target, recipient, pool = name, route.principal, basis
                    break
    if not recipient or target == selection.PM:
        if backoff:
            item.body = {**item.body, pickup_backoff.EXHAUSTED: pickup_backoff.unavailable(backoff, busy)}
        return False
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    attempt = details.get("attempt", 0) + 3
    task.responsible = target
    task.updated_at = now
    task.next_checkpoint_at = now + ACK
    await issue(db, task, attempt, recipient=recipient)
    await _record_sent(db, item, task, now, attempt, recipient=recipient, verify_access=access_required,
                       pool=pool)
    return True


async def _private_wait(db, task, now):
    grant = await policy_repo.current_grant(db, task.room, task.project)
    allowed = policy_repo.principals_of(grant)
    if grant and not any(pm_models.private_recipient(p, "DOT", configured=True) for p in allowed):
        return "В допуске проекта нет учётной записи, которой можно выдать личную задачу."
    profiles = await pm_models.profiles(db, now)
    if not any((not grant or p in allowed) and pm_models.private_recipient(p, name, configured=bool(grant))
               for p, name, _ in profiles.values()):
        return "Нет активного профиля исполнителя с нужной ролью и допуском."
    return "Профиль есть. Для выдачи нужны связь, свободное место и подтверждение доступа."


async def _wait_with_server(db: AsyncSession, item: Item, task: Task, now: datetime) -> bool:
    exhausted = item.body.get(pickup_backoff.EXHAUSTED) or []
    reason = ("Получатель не подтвердил приём. Диспетчер повторит подбор."
              if item.body.get("unanswered") else
              "Сейчас нет свободного исполнителя на связи. Диспетчер повторит подбор.")
    if exhausted:
        reason = pickup_backoff.reason(exhausted)
    if task.project and await pm_access.configured(db, task.project):
        reason += " Для этого проекта нужен действующий доступ."
    if pm_models.private_project(task.project):
        prefix = (pickup_backoff.reason(exhausted) + " " if exhausted
                  else "Получатель не подтвердил приём. " if item.body.get("unanswered") else "")
        reason = prefix + await _private_wait(db, task, now)
        reason += " Нужен Дуэт, DOT или отдельный исполнитель с допуском. Общая учётная запись dot не подходит."
    if await common_pool.card_closed(db, task):
        reason += " " + common_pool.DEVICE
    if await common_pool.message_closed(db, task):
        reason += " " + common_pool.INCOMING
    if task.responsible != SERVER_DISPATCHER or item.body.get("reason") != reason:
        task.responsible, task.updated_at = SERVER_DISPATCHER, now
        await record_event(
            db, room=task.room, task_id=task.task_id, kind="metadata_updated",
            agent="office_dashboard", source_kind="service", text=reason,
            data={"responsible": SERVER_DISPATCHER, "delivery": "server_dispatcher"},
        )
    pending = {k: v for k, v in item.body.items() if k not in {"deadline", "sent_at", "recipient", "pool"}}
    item.body = await pickup_backoff.settle(db, task, pending, exhausted)
    jobs.finish(item, "waiting_executor", target=SERVER_DISPATCHER, reason=reason,
                due=now + timedelta(seconds=30))
    return is_canary(task.project)


async def _advance(db: AsyncSession, item: Item, task: Task, now: datetime, *,
                   server_dispatcher: bool = False) -> bool:
    details = item.body
    origin = datetime.fromisoformat(details["at"])
    if task.status in ("done", "cancelled"):
        jobs.finish(item, task.status)
        return False
    recipient = details.get("recipient") if details.get("target") == task.responsible else None
    if proof := await _accepted(db, task, now, recipient=recipient):
        await pool_limits.answered(db, details)
        jobs.finish(
            item,
            "accepted",
            accepted_at=jobs.stamp(now),
            accepted_ms=jobs.elapsed(origin, now),
            **proof,
        )
        return False
    if not await _safe(db, task):
        jobs.finish(item, "protected")
        return False
    # Never race an active office_accept offer with a second delivery.
    if await db.scalar(select(Offer.offer_id).where(
            Offer.room == task.room, Offer.task_id == task.task_id,
            Offer.state == "sent", Offer.expires_at > now).limit(1)):
        jobs.finish(item, "offered", due=now + CHECK)
        return False
    if machine := await device_route.requested_machine(db, task):
        from dashboard.console.inbox.device_delivery import deliver_device
        await deliver_device(db, item, task, now, machine)
        return False
    policy = await pm_models.policy_for(db, task)
    if policy and "access_required" in policy:
        return await _deliver_pm(db, item, task, now, policy)
    if policy and not policy.get("manual"):
        rerouted = await _reroute(db, item, task, now, policy)
        if rerouted is not None:
            return rerouted
    # Server_Dispatcher is a queue, never a recipient. A dashboard worker
    # inheriting a ticket must keep the same access checks and ACK clock.
    automatic = not policy and task.auto_pickup and not await pm_models.owner_assigned(db, task)
    private = pm_models.private_project(task.project)
    grant = bool(automatic and task.project and await pm_access.configured(db, task.project))
    addressed = bool(recipient and details.get("sent_at") and details.get("deadline"))
    withdrawn = automatic and addressed and await _withdrawn(db, task, details, configured=grant)
    server_routing = automatic and (server_dispatcher or private or grant or details.get("verify_access")
                                    or withdrawn or task.responsible == SERVER_DISPATCHER)
    if server_routing and not server_dispatcher and (await live_dispatcher.read_state(db))["owner_paused"]:
        jobs.finish(item, details["state"], due=now + timedelta(seconds=30))
        return False
    if (server_routing and details.get("escalated_at") and not private and is_canary(task.project)
            and task.responsible not in DISPATCHERS):
        # An existing escalation to the offer pool stays there when a new
        # workspace proof arrives. _recover_offer rechecks access and epoch.
        jobs.finish(item, "escalated", due=now + timedelta(seconds=30))
        return True
    if grant or details.get("verify_access"):
        addressed = addressed and grant and details.get("verify_access")
    if private:
        addressed = addressed and pm_models.private_recipient(recipient, task.responsible, configured=grant)
    if server_routing and (not task.responsible or task.responsible in DISPATCHERS or withdrawn
                           or (private or grant or details.get("verify_access")) and not addressed):
        if await _retry_automatic(db, item, task, now, server_routing=True):
            return False
        return await _wait_with_server(db, item, task, now)
    previous_target = details.get("target")
    target_changed = previous_target != task.responsible and (
        previous_target is not None or details.get("escalated_at")
    )
    if target_changed and task.responsible in PRINCIPALS:
        # Keep distinct message IDs for the new request and its deadline escalation.
        attempt = details.get("attempt", 0) + 3
        await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
        await issue(db, task, attempt)
        task.next_checkpoint_at = now + ACK
        await _record_sent(db, item, task, now, attempt)
        return False
    if not task.responsible:
        if not task.auto_pickup:
            jobs.finish(item, "manual")
            return False
        task.responsible, _ = await coordinator.choose(db, now, selection.PM)
    if details.get("escalated_at"):
        if not policy and await _retry_automatic(db, item, task, now, server_routing=server_routing):
            return False
        if server_routing:
            return await _wait_with_server(db, item, task, now)
        state = "escalated" if details["state"] == "offered" else details["state"]
        jobs.finish(item, state, due=now + timedelta(seconds=30))
        return task.auto_pickup and is_canary(task.project)
    if task.responsible not in PRINCIPALS and not (recipient and details.get("sent_at")):
        if server_routing:
            if await _retry_automatic(db, item, task, now, server_routing=True):
                return False
            return await _wait_with_server(db, item, task, now)
        # No guessing an account from a label. Alert the dispatcher once.
        await issue(db, task, details.get("attempt", 0) + 2, reserve=True)
        jobs.finish(
            item, "unroutable", target=task.responsible, due=now + timedelta(seconds=30),
            escalated_at=jobs.stamp(now),
        )
        return False
    if "sent_at" not in details:
        prior = await db.scalar(
            select(Message.id)
            .where(
                Message.room == task.room,
                Message.task_id == task.task_id,
                Message.status == "request",
                Message.to_agent == PRINCIPALS[task.responsible],
            )
            .limit(1)
        )
        attempt = details.get("attempt", 0)
        if not prior or attempt:
            await issue(db, task, attempt)
        await _record_sent(db, item, task, now, attempt)
        return False
    deadline = datetime.fromisoformat(details["deadline"])
    if now < deadline:
        jobs.finish(item, details["state"], due=min(deadline, now + CHECK))
    elif not policy and await _retry_automatic(db, item, task, now, server_routing=server_routing):
        return False
    elif server_routing:
        return await _wait_with_server(db, item, task, now)
    else:
        await issue(db, task, details.get("attempt", 0) + 2, reserve=True)
        jobs.finish(
            item, "escalated", due=now + timedelta(seconds=30), escalated_at=jobs.stamp(now)
        )
    return False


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
        if not task or task.updated_at != updated_at or not await _safe(db, task):
            return
        await live.reopen_offer(db, task, utc_naive_now(), previous_epoch=epoch,
                                ranked=result.executor_ids)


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
        await _recover_offer(room, task_id)
