"""Delivery to Room is durable. Only a live, matching lease confirms receipt."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from functools import partial

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import live_dispatcher
from vera_shared.office import common_pool, device_route, fitness, pm_access, pm_models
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
from vera_shared.office.name_book import shown_name
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext
from vera_shared.office.registry.directory import PgExecutorDirectory
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox import (
    assignment,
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
HOLD_CHECK = timedelta(seconds=15)
PRINCIPALS = dict(common_pool.DIRECTORY)


async def issue(db: AsyncSession, task: Task, attempt: int, *, reserve: bool = False, recipient: str | None = None,
                session: str | None = None) -> str:
    """Return the account that the request went to. The ticket must name the same one."""
    target = task.responsible
    if reserve:
        pick = await coordinator.choose(db, utc_naive_now(), DISPATCHER)
        if not pick.recipient:
            return recipient or ""  # every coordinator is gone, the card itself shows that nobody took it
        target, recipient = pick.name, recipient or pick.recipient
    if not target or not recipient and target not in PRINCIPALS:
        raise ValueError("unknown delivery route")
    recipient = recipient or await selection._account(db, task.room, target, utc_naive_now())
    payload = selection.pickup_request(
        task.room, task.task_id, target, recipient, attempt=attempt, reserve=reserve, session=session
    )
    await add_message(db, **payload)
    return recipient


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
    if target and target not in PRINCIPALS and target == recipient == task.lease_holder:
        # The card was addressed to the whole account. Any of its live sessions that suits the card may take it.
        inst = await db.get(Instance, task.holder_instance) if task.holder_instance else None
        if (task.holder_instance and (not inst or inst.epoch != task.holder_epoch or inst.principal != recipient)
                or await fitness.withheld(db, task, task.holder_instance)):
            return None
        return await _lease_proof(db, task)
    if target and (task.holder_session or task.lease_holder) == target:
        policy = await pm_models.policy_for(db, task)
        principal = (policy["executor_principal"] if policy and policy.get("executor_principal")
                     and policy.get("responsible") == target else recipient or PRINCIPALS.get(target, target))
        if task.lease_holder == principal or target == "DOT" and common_pool.in_directory(task.lease_holder, target):
            return await _lease_proof(db, task)
    return None


async def _lease_proof(db: AsyncSession, task: Task) -> Row:
    """The card was taken on purpose, by its number or by the owner's choice. What the holder lacks stays on record."""
    lacking = await fitness.missing(db, task.holder_instance, await fitness.card_needs(db, task))
    return {"via": "lease", **({"unproven": lacking.names} if lacking else {})}


async def _warn_owner(db: AsyncSession, item: Item, task: Task, now: datetime) -> None:
    """The executor chosen by the owner is never replaced. A doubt about its passport is shown instead."""
    warning = None
    if (task.status == "open" and task.responsible and task.responsible not in DISPATCHERS
            and (needs := await fitness.card_needs(db, task)) and await pm_models.owner_assigned(db, task)
            and (lacking := await assignment.unproven(db, task, now, needs))):
        warning = (f"Исполнителя {await shown_name(db, task.responsible)} назначил владелец, поэтому замены не будет. "
                   f"Его паспорт не подтверждает: {lacking}.")
    if warning == item.body.get("warning"):
        return
    item.body = {**item.body, "warning": warning}
    if warning:
        await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                           agent="office_dashboard", source_kind="service", text=warning,
                           data={"owner_choice": task.responsible})


async def _record_sent(db: AsyncSession, item: Item, task: Task, now: datetime, attempt: int,
                       *, recipient: str | None = None, pool: Row | None = None,
                       chosen: assignment.Assignee | None = None) -> None:
    deadline = now + ACK
    if not task.next_checkpoint_at or task.next_checkpoint_at > deadline:
        task.next_checkpoint_at = deadline
    await record_event(
        db, room=task.room, task_id=task.task_id, kind="metadata_updated",
        agent="office_dashboard", source_kind="service",
        data={"responsible": task.responsible, "next_checkpoint_at": task.next_checkpoint_at.isoformat(),
              **({"pool": pool} if pool else {}),
              **({"assigned": chosen.name} if chosen else {}),
              **(chosen.ticket if chosen and chosen.name == task.responsible else {})},
    )
    dropped = {"escalated_at", "reason", "pool", "verify_access", "instance", "epoch",
               pickup_backoff.EXHAUSTED, pickup_backoff.WAIT}
    item.body = ({key: value for key, value in item.body.items() if key not in dropped}
                 | ({"pool": pool} if pool else {})
                 | (chosen.ticket if chosen and chosen.name == task.responsible else {}))
    jobs.finish(
        item, "sent", target=task.responsible, due=now + CHECK,
        recipient=recipient or PRINCIPALS.get(task.responsible),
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
        await _record_sent(db, item, task, now, 0, recipient=recipient, pool=pool)


async def shared(db: AsyncSession, task: Task) -> Row | None:
    """The reason to offer this card to the common pool, or None if it stays with its own executors."""
    if task.owner or await common_pool.card_closed(db, task):
        return None
    return common_pool.evidence(task.project, task.task_id, is_personal(task))


async def _withdrawn(db: AsyncSession, task: Task, ticket: Row) -> bool:
    """A corrected project or a device added to the text ends a request that only the old state allowed."""
    if is_personal(task):
        return not pm_models.private_recipient(ticket.get("recipient") or "", task.responsible)
    return bool(ticket.get("pool")) and not await shared(db, task)


async def _hold(db: AsyncSession, item: Item, task: Task, now: datetime, details: Row) -> bool:
    """Nobody else can take the card, so an unread request waits for the next visit of its session.

    The deadline stays in the past. Another session may take the card through room_task_next, and
    every pass looks for another executor again."""
    if (details["state"] != "sent" or details.get("target") != task.responsible
            or await _withdrawn(db, task, details)):
        return False
    until = (pickup_backoff.closes_at(details) if details.get(pickup_backoff.WAIT)
             else await pickup_backoff.unread_until(db, task.room, details, now))
    if not until or now >= until:
        return False
    if not task.next_checkpoint_at or task.next_checkpoint_at <= now:
        task.next_checkpoint_at = until
    # The search for another executor must not leave a pause for the request that is still open.
    item.body = details
    jobs.finish(item, "sent", due=min(until, now + HOLD_CHECK), wait_until=jobs.stamp(until))
    return True


async def _deliver_pm(db, item, task, now, policy):
    """Recheck presence under the task lock before every new delivery."""
    details = before = item.body
    if policy.get("manual") and (chosen := await pickup_backoff.assigned_at(db, task)):
        details = pickup_backoff.forget(details, task.responsible, chosen)
    renewed = "deadline" in item.body and "deadline" not in details
    busy: set[str] = set()
    lacking: Counter = Counter()
    pool = None if policy.get("manual") else await shared(db, task)
    needs = await fitness.card_needs(db, task)
    find = partial(
        selection.pm_routes, db, now, task.project, policy["title"] + " " + policy["goal"],
        skip_task=task.task_id, manual=policy.get("manual"), common_pool=bool(pool), busy=busy,
        account=policy.get("executor_principal"), needs=needs, models=policy.get("models") or ())

    async def routes_now(**kwargs):
        lacking.clear()  # the reason tells about the last search only
        return await find(lacking=lacking, **kwargs)

    routes = await routes_now()
    target = task.responsible
    deadline = datetime.fromisoformat(details["deadline"]) if details.get("deadline") else None
    closes = pickup_backoff.closes_at(details)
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
    if (deadline and closes and now >= deadline and target and target not in DISPATCHERS
            and (unchanged and details["state"] != "waiting_model"
                 or automatic and target == details.get("target"))):
        missed[target] = min(now, closes)
        if not await pickup_backoff.unread_until(db, task.room, details, now):
            await pool_limits.missed(db, task, details, missed[target])
    # A live session can miss one delivery while it is busy. Let new activity
    # after the missed deadline re-enable it once its growing cooldown has elapsed.
    backoff = await pickup_backoff.assess(db, task, details, missed, now, manual=not automatic)
    if backoff.avoid:
        routes = await routes_now(avoid=backoff.avoid)
        current = routes.get(target)
        unchanged = bool(unchanged and current and current.principal == policy.get("executor_principal"))
        missed.pop("DOT", None)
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
                               pool=pool if current.pooled else None)
        else:
            jobs.finish(item, "sent", due=min(deadline, now + CHECK))
        return False
    replacement = next((label for label in routes if label not in expired), None)
    if not replacement:
        recipient = details.get("recipient")
        if (automatic and details["state"] == "sent" and target and target not in DISPATCHERS
                and target == details.get("target") and deadline and now < deadline
                and recipient and recipient == policy.get("executor_principal")
                and not await _withdrawn(db, task, details)):
            # A brief loss of presence must not discard the outstanding pickup request.
            jobs.finish(item, "sent", due=min(deadline, now + CHECK))
            return False
        if (deadline and now >= deadline and recipient and recipient == policy.get("executor_principal")
                and await _hold(db, item, task, now, before)):
            return False
        reason = (pm_models.waiting(is_personal(task)) if not policy.get("manual")
                  else "Назначенный владельцем исполнитель пока недоступен.")
        if not policy.get("manual") and policy.get("models"):
            reason = selection.waiting_for(policy["models"], lacking) + " " + reason
        if exhausted:
            reason = pickup_backoff.reason(exhausted)
        if not policy.get("manual") and await common_pool.card_closed(db, task):
            reason += " " + common_pool.DEVICE
        if not policy.get("manual") and needs:
            reason += f" {needs}"
        if automatic:
            if target != SERVER_DISPATCHER:
                task.responsible, task.updated_at = SERVER_DISPATCHER, now
                if deadline and task.next_checkpoint_at in (deadline, closes):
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
            pending = {k: v for k, v in details.items()
                       if k not in {"deadline", "sent_at", "recipient", "pool", pickup_backoff.WAIT}}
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
    pm = await db.get(Item, ("office_pm", task.task_id), with_for_update=True, populate_existing=True)
    why = selection.route_reason(route) if policy.get("models") else None
    pm.body = {**pm.body, "responsible": replacement, "executor_principal": route.principal,
               "executor_model": route.model, "executor_reason": why}
    if policy.get("models") and route.below and pm.body.get("trusted", True) and not pm.body.get("qa_required"):
        # A model below the brief is checked by QA, as the reason says. Once per card.
        pm.body = {**pm.body, "qa_required": True}
        await record_event(db, room=task.room, task_id=task.task_id, kind="qa_required", agent="office_dashboard",
                           source_kind="service", data={"role": "developer", **{k: pm.body.get(k) for k in (
                               "complexity", "models", "qa_required", "decision_reason", "executor_model")}})
    await issue(db, task, attempt, recipient=route.principal)
    item.body = {k: v for k, v in details.items() if k != "reason"} | retry_context
    await _record_sent(db, item, task, now, attempt, recipient=route.principal,
                       pool=pool if route.pooled else None)
    await _complete_pm_issue(db, task, pm, route, why)
    return False


async def _complete_pm_issue(db, task, pm, route, why: str | None) -> None:
    """A waiting brief is issued once, in the same locked transaction as its first delivery."""
    from dashboard.console import office_pm
    from dashboard.console.inbox import repo

    if pm.body.get("state") != "ready" or pm.body.get("stage") != office_pm.CHOOSING:
        return
    waiting = pm.body.get("reason")
    pm.body = {**pm.body, "stage": office_pm.ISSUED,
               "reason": office_pm.ISSUED + (" · " + why if why else "")}
    label = "Прямое поручение" if pm.body.get("trusted") else "Просьба из входящих"
    for source in sorted(set(pm.body.get("sources", ()))):
        receipt = await db.get(Item, (repo.RECEIPT, source), with_for_update=True, populate_existing=True)
        if (receipt and receipt.body.get("task_id") == task.task_id
                and receipt.body.get("reason") == waiting):
            receipt.body = {**receipt.body, "pm_preparing": False, "reason": f"{label} · ТЗ готово"}
    if why:
        await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                           agent="office_dashboard", source_kind="service", text=why,
                           data={"executor_model": route.model, "models": pm.body["models"], "quota": route.quota,
                                 "reserve": route.reserve, "below": route.below})


async def _unfit_name(db: AsyncSession, task: Task, needs: fitness.Needs, now: datetime) -> bool:
    """No live session under the name in the card proves what the card needs."""
    if not needs:
        return False
    fit = {label for label, _ in await fitness.fitting(db, needs, now)}
    return (task.responsible or "").casefold() not in fit


async def _reroute(db, item, task, now, policy) -> bool | None:
    """A changed passport or an unanswered offer must not lift PM requirements."""
    details = item.body
    known = await selection.declared_models(db, now)
    needs = await fitness.card_needs(db, task)
    valid = task.responsible in known and not await _unfit_name(db, task, needs, now)
    expired = details.get("deadline") and datetime.fromisoformat(details["deadline"]) <= now
    if valid and not expired and details["state"] != "waiting_model":
        return None
    target, principal, _ = await selection.select_executor(
        task.project, "tech", policy["title"] + " " + policy["goal"],
        private=is_personal(task), require_profile=True, skip_task=task.task_id, needs=needs,
        exclude=[task.responsible] if expired and valid and not details.get("profile_lost") else [])
    if not principal or target not in known:
        if valid and expired and await _hold(db, item, task, now, details):
            return False
        if not valid:
            await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
        jobs.finish(item, "waiting_model", reason=f"{pm_models.waiting()} {needs}".strip(),
                    profile_lost=not valid, due=now + timedelta(seconds=15))
        return task.auto_pickup and is_canary(task.project)
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    attempt = details.get("attempt", 0) + 3
    task.responsible = target
    task.updated_at = now
    task.next_checkpoint_at = now + ACK
    pm = await db.get(Item, ("office_pm", task.task_id))
    pm.body = {**policy, "responsible": target, "executor_model": known[target]}
    await issue(db, task, attempt, recipient=principal)
    item.body = {k: v for k, v in item.body.items() if k not in ("reason", "profile_lost")}
    await _record_sent(db, item, task, now, attempt, recipient=principal)
    return False


def _role(task: Task) -> tuple[str, str]:
    goal = " ".join(part for part in (task.title, task.next_action) if part)
    return goal, fitness.inbox_profile(task) or fitness.direct_role(goal)


async def _retry_automatic(db, item, task, now, *, server_routing=False) -> bool:
    """Ask the executor named by the author, then move an unanswered card to a different suitable one."""
    if not task.auto_pickup or not (task.project or server_routing) or await pm_models.owner_assigned(db, task):
        return False
    details = item.body
    deadline = datetime.fromisoformat(details["deadline"]) if details.get("deadline") else None
    closes = pickup_backoff.closes_at(details)
    missed = {name: datetime.fromisoformat(at) for name, at in details.get("unanswered_at", {}).items()}
    for name in details.get("unanswered", ()):
        if name not in DISPATCHERS:
            missed.setdefault(name, deadline or datetime.fromisoformat(details["at"]))
    if (deadline and closes and deadline <= now and task.responsible == details.get("target")
            and task.responsible and task.responsible not in DISPATCHERS):
        missed[task.responsible] = min(now, closes)
        if not await pickup_backoff.unread_until(db, task.room, details, now):
            await pool_limits.missed(db, task, details, missed[task.responsible])

    goal, role = _role(task)
    profile = fitness.inbox_profile(task)
    specialist = "Acer_Inbox" if profile in {"ops", "personal", "reply", "finance"} else None
    grant = server_routing and await pm_access.configured(db, task.project)
    ranked = grant or server_routing and is_personal(task)
    basis = await shared(db, task) if server_routing else None
    needs = await fitness.card_needs(db, task)
    chosen = await assignment.assignee(db, task, now, needs) if server_routing else None
    author = assignment.barred_author(chosen, task)
    own_names = [name for name in PRINCIPALS if author and common_pool.in_directory(author, name)]
    busy: set[str] = set()
    find = partial(selection.pm_routes, db, now, task.project, goal, private=is_personal(task),
                   skip_task=task.task_id, busy=busy, needs=needs)
    routes = await find(specialist=specialist, common_pool=bool(basis)) if ranked else {}
    avoid: frozenset[str] = frozenset()
    facts, backoff, pool = {}, None, None
    if server_routing:
        backoff = await pickup_backoff.assess(db, task, details, missed, now)
        if avoid := backoff.avoid:
            missed.pop("DOT", None)
            if ranked:
                routes = await find(specialist=specialist, common_pool=bool(basis), avoid=avoid)
        missed = {name: at for name, at in (missed | backoff.blocked).items()
                  if name in backoff.blocked or (
                      grant and (name not in routes or not routes[name].seen_at
                                 or routes[name].seen_at <= at))}
        facts = {pickup_backoff.MISSES: backoff.misses, pickup_backoff.EXHAUSTED: backoff.exhausted}
    item.body = {**details, **facts, "unanswered": sorted(missed),
                 "unanswered_at": {name: jobs.stamp(at) for name, at in missed.items()}}
    session = None
    if chosen and chosen.ready and backoff and chosen.name not in backoff.blocked:
        target, recipient = chosen.name, chosen.principal
        session = chosen.session if chosen.session != target else None
    elif ranked:
        target = next((name for name, route in routes.items() if name not in missed
                       and name not in own_names and route.principal != author), None)
        recipient = routes[target].principal if target else None
        pool = basis if target and routes[target].pooled else None
    else:
        target, recipient, _ = await selection.select_executor(
            task.project, role, goal, private=is_personal(task), exclude={*missed, *own_names},
            skip_task=task.task_id, require_profile=server_routing, inbox_specialist=bool(specialist),
            busy=busy, avoid=avoid, needs=needs)
        if basis and not recipient:
            standby = await find(standby=True, avoid=avoid)
            for name, route in standby.items():
                if name not in missed and name not in own_names and route.principal != author:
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
    await issue(db, task, attempt, recipient=recipient, session=session)
    await _record_sent(db, item, task, now, attempt, recipient=recipient, pool=pool, chosen=chosen)
    return True


async def _private_wait(db: AsyncSession, now: datetime) -> str:
    known = await pm_models.profiles(db, now, unknown=True)
    if not any(pm_models.private_recipient(principal, name) for principal, name, _ in known.values()):
        return "Личные и семейные карточки берут только Дуэт и DOT. Сейчас их нет на связи."
    return ("Личные и семейные карточки берут только Дуэт и DOT. Они на связи, но заняты, на паузе "
            "или не слушают Room.")


async def _wait_with_server(db: AsyncSession, item: Item, task: Task, now: datetime) -> bool:
    exhausted = item.body.get(pickup_backoff.EXHAUSTED) or []
    needs = await fitness.card_needs(db, task)
    chosen = await assignment.assignee(db, task, now, needs)
    # The named executor may be on line and free, only not admitted to this project. Say so instead of "nobody".
    denied = (await assignment.denied(db, task, now)
              if chosen and not chosen.principal and not item.body.get("unanswered") else "")
    reason = ("Получатель не подтвердил приём. Диспетчер повторит подбор."
              if item.body.get("unanswered") else
              f"{denied} Диспетчер повторит подбор." if denied else
              "Сейчас нет свободного исполнителя на связи. Общую работу получают сессии, "
              "которые слушают Room с pool=true. Диспетчер повторит подбор.")
    if exhausted:
        reason = pickup_backoff.reason(exhausted)
    if is_personal(task):
        prefix = (pickup_backoff.reason(exhausted) + " " if exhausted
                  else "Получатель не подтвердил приём. " if item.body.get("unanswered") else "")
        reason = prefix + await _private_wait(db, now)
    if await common_pool.card_closed(db, task):
        reason += " " + common_pool.DEVICE
    if needs:
        reason += f" {needs}"
    # The card keeps the executor chosen by its author. Without a valid one it returns to the queue.
    keeper = chosen.name if chosen and chosen.principal else SERVER_DISPATCHER
    if chosen and chosen.missing:
        reason += f" Паспорт {chosen.name} не подтверждает: {chosen.missing}."
    if chosen and chosen.principal:
        reason += f" Карточка остаётся за назначенным исполнителем: {chosen.name}."
    if task.responsible != keeper or item.body.get("reason") != reason:
        task.responsible, task.updated_at = keeper, now
        await record_event(
            db, room=task.room, task_id=task.task_id, kind="metadata_updated",
            agent="office_dashboard", source_kind="service", text=reason,
            data={"responsible": keeper, "delivery": "server_dispatcher",
                  **({"assigned": chosen.name} if chosen else {})},
        )
    pending = {k: v for k, v in item.body.items()
               if k not in {"deadline", "sent_at", "recipient", "pool", "instance", "epoch", pickup_backoff.WAIT}}
    item.body = await pickup_backoff.settle(db, task, pending, exhausted)
    jobs.finish(item, "waiting_executor", target=keeper, reason=reason,
                due=now + timedelta(seconds=30))
    return is_canary(task.project)


async def _advance(db: AsyncSession, item: Item, task: Task, now: datetime, *,
                   server_dispatcher: bool = False) -> bool:
    details = item.body
    origin = datetime.fromisoformat(details["at"])
    if task.status in FINAL_STATUSES:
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
    await _warn_owner(db, item, task, now)
    if is_self_pickup(task.project):
        # Executors take the card from the queue themselves. "protected" lets a rollback re-arm the ticket.
        jobs.finish(item, "protected")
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
    # inheriting a ticket must keep the same checks and ACK clock.
    automatic = not policy and task.auto_pickup and not await pm_models.owner_assigned(db, task)
    private = is_personal(task)
    grant = bool(automatic and await pm_access.configured(db, task.project))
    addressed = bool(recipient and details.get("sent_at") and details.get("deadline"))
    withdrawn = automatic and addressed and await _withdrawn(db, task, details)
    # A named executor gets no request until its passport proves what the card needs.
    chosen, misfit = None, False
    if (automatic and not addressed and task.responsible and task.responsible not in DISPATCHERS
            and (needs := await fitness.card_needs(db, task))):
        chosen = await assignment.assignee(db, task, now, needs)
        # A card that already waits follows the pauses of pickup_backoff before the next request.
        misfit = (not chosen.ready or details["state"] == "waiting_executor" if chosen
                  else await _unfit_name(db, task, needs, now))
    if (automatic and not task.responsible and not server_dispatcher
            and (await coordinator.choose(db, now, selection.PM)).owner not in PRINCIPALS):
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
        recipient = await issue(db, task, attempt, recipient=chosen.principal if chosen else None)
        task.next_checkpoint_at = now + ACK
        await _record_sent(db, item, task, now, attempt, recipient=recipient, chosen=chosen)
        return False
    if not task.responsible:
        if not task.auto_pickup:
            jobs.finish(item, "manual")
            return False
        task.responsible = (await coordinator.choose(db, now, selection.PM)).owner or SERVER_DISPATCHER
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
        # The route handler may have sent this request already. Its message names the account.
        attempt = details.get("attempt", 0)
        request = selection.pickup_request(task.room, task.task_id, task.responsible, "", attempt=attempt)
        recipient = await db.scalar(select(Message.to_agent).where(
            Message.room == task.room, Message.message_id == request["message_id"]))
        if recipient and not common_pool.in_directory(recipient, task.responsible):
            # It went to the previous assignee. The new one needs a message of its own.
            recipient, attempt = None, attempt + 3
        recipient = recipient or await issue(db, task, attempt, recipient=chosen.principal if chosen else None)
        await _record_sent(db, item, task, now, attempt, recipient=recipient, chosen=chosen)
        return False
    deadline = datetime.fromisoformat(details["deadline"])
    if now < deadline:
        jobs.finish(item, details["state"], due=min(deadline, now + CHECK))
    elif (not policy and await _retry_automatic(db, item, task, now, server_routing=server_routing)
          or await _hold(db, item, task, now, details)):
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
