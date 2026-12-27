"""Another executor for a card whose executor does not fit or did not answer. The owner's choice is never replaced."""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import (
    assignment,
    delivery_hold,
    delivery_issue,
    pickup_backoff,
    pool_limits,
    selection,
)
from vera_shared.office import (
    common_pool,
    fitness,
    pm_access,
    pm_lease_refusal,
    pm_owner_choice,
)
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.name_book import shown_name
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event


async def _warn_owner(db: AsyncSession, item: Item, task: Task, now: datetime) -> None:
    """The executor chosen by the owner is never replaced. A doubt about its passport is shown instead."""
    warning = None
    if (task.status == "open" and task.responsible and task.responsible not in DISPATCHERS
            and (needs := await fitness.card_needs(db, task)) and await pm_owner_choice.owner_assigned(db, task)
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
        if valid and expired and await delivery_hold._hold(db, item, task, now, details):
            return False
        if not valid:
            await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
        jobs.finish(item, "waiting_model", reason=f"{pm_lease_refusal.waiting()} {needs}".strip(),
                    profile_lost=not valid, due=now + timedelta(seconds=15))
        return task.auto_pickup and is_canary(task.project)
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    attempt = details.get("attempt", 0) + 3
    task.responsible = target
    task.updated_at = now
    task.next_checkpoint_at = now + delivery_issue.ACK
    pm = await db.get(Item, ("office_pm", task.task_id))
    pm.body = {**policy, "responsible": target, "executor_model": known[target]}
    await delivery_issue.issue(db, task, attempt, recipient=principal)
    item.body = {k: v for k, v in item.body.items() if k not in ("reason", "profile_lost")}
    await delivery_issue._record_sent(db, item, task, now, attempt, recipient=principal)
    return False


def _role(task: Task) -> tuple[str, str]:
    goal = " ".join(part for part in (task.title, task.next_action) if part)
    return goal, fitness.inbox_profile(task) or fitness.direct_role(goal)


async def _retry_automatic(db, item, task, now, *, server_routing=False) -> bool:
    """Ask the executor named by the author, then move an unanswered card to a different suitable one."""
    if not task.auto_pickup or not (task.project or server_routing) or await pm_owner_choice.owner_assigned(db, task):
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
    basis = await delivery_hold.shared(db, task) if server_routing else None
    needs = await fitness.card_needs(db, task)
    chosen = await assignment.assignee(db, task, now, needs) if server_routing else None
    author = assignment.barred_author(chosen, task)
    own_names = [name for name in delivery_issue.PRINCIPALS if author and common_pool.in_directory(author, name)]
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
    task.next_checkpoint_at = now + delivery_issue.ACK
    await delivery_issue.issue(db, task, attempt, recipient=recipient, session=session)
    await delivery_issue._record_sent(db, item, task, now, attempt, recipient=recipient, pool=pool, chosen=chosen)
    return True
