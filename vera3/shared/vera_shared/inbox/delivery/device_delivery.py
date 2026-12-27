"""Single addressed delivery for an explicitly named Office device."""
from datetime import datetime, timedelta

from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery_issue, pickup_backoff, selection
from vera_shared.office import device_route, fitness, pm_executor_profiles
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.registry import registry_repo
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event


async def deliver_device(db, item, task, now, machine):
    busy: set[str] = set()
    needs = await fitness.card_needs(db, task)
    profiles = await pm_executor_profiles.profiles(db, now, unknown=is_personal(task))
    regs = {reg.executor_id: reg for reg in await registry_repo.current_executors(db)}
    info = item.body
    previous = info.get("device_binding")
    # DOT may listen on two machines under two accounts. Only the one on this device fits.
    here_dots = [principal for ident, (principal, label, _) in profiles.items()
                 if label == "DOT" and (reg := regs.get(ident))
                 and await device_route.machine_access(db, task, machine, ident, reg.epoch, label, now)]
    account = previous["recipient"] if previous else next(iter(here_dots), None)
    routes = await selection.pm_routes(db, now, task.project, task.title,
                                       private=is_personal(task), skip_task=task.task_id, busy=busy,
                                       account=account, needs=needs)
    expired = info.get("deadline") and now >= datetime.fromisoformat(info["deadline"])
    # Old two-element entries have no expiry. Give them one bounded cooldown.
    retry_at = jobs.stamp(now + delivery_issue.ACK)
    missed = {}
    for ident, epoch, *expiry in info.get("device_missed", ()):
        until = expiry[0] if expiry else retry_at
        if until > jobs.stamp(now):
            missed[ident, epoch] = until
    if previous and expired:
        missed[previous["instance"], previous["epoch"]] = retry_at
    backoff = await pickup_backoff.assess(
        db, task, info, {previous["responsible"]: datetime.fromisoformat(info["deadline"])}
        if previous and expired else {}, now, dots=here_dots)
    if backoff.avoid:
        routes = await selection.pm_routes(db, now, task.project, task.title,
                                           private=is_personal(task), skip_task=task.task_id, busy=busy,
                                           avoid=backoff.avoid, needs=needs)
    ready, here = {}, set()
    for ident, (principal, label, _) in profiles.items():
        reg = regs.get(ident)
        if (reg and label in busy and backoff.exhausted
                and await device_route.machine_access(db, task, machine, ident, reg.epoch, label, now)):
            here.add(label)
        if (not reg or label not in routes or routes[label].principal != principal
                or (ident, reg.epoch) in missed or label in backoff.blocked
                or not await device_route.machine_access(
                    db, task, machine, ident, reg.epoch, label, now)):
            continue
        ready[label] = {"device_route": machine, "responsible": label, "recipient": principal,
                        "instance": ident, "epoch": reg.epoch, "fence": task.fencing_token}
    if previous and ready.get(task.responsible) == previous and not expired:
        jobs.finish(item, "sent", due=now + delivery_issue.CHECK)
        return
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    item.body = {**info, "device_missed": [[*pair, until] for pair, until in missed.items()],
                 pickup_backoff.MISSES: backoff.misses}
    target = next((label for label in routes if label in ready), None)
    if not target:
        reason = ("Нет подтверждения приёма. Проверьте подключение исполнителя к Офису."
                  if missed else "Нет свободного слушателя с подтверждённым доступом. "
                  "Подключите исполнителя на нужном устройстве и подтвердите рабочую папку.")
        exhausted = pickup_backoff.unavailable(backoff, here)
        if exhausted:
            reason = pickup_backoff.reason(exhausted)
        if needs.code or needs.windows:
            reason += f" {needs}"
        if machine == "?":
            reason = f"Работа нужна на нескольких устройствах. {needs}".strip()
        item.body = await pickup_backoff.settle(db, task, item.body, exhausted)
        task.responsible = SERVER_DISPATCHER
        if previous or info.get("reason") != reason:
            await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                               agent="office_dashboard", source_kind="service", text=reason,
                               data={"responsible": task.responsible, "device_route": machine})
        jobs.finish(item, "waiting_executor", target=task.responsible, reason=reason,
                    device_binding=None, due=now + timedelta(seconds=30))
        return
    binding = ready[target]
    task.responsible, task.updated_at = target, now
    attempt = info.get("attempt", 0) + 3
    await delivery_issue.issue(db, task, attempt, recipient=binding["recipient"])
    await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                       agent="office_dashboard", source_kind="service",
                       data={**binding, "until": jobs.stamp(now + delivery_issue.ACK)})
    item.body = {**item.body, "device_binding": binding, "reason": None}
    await delivery_issue._record_sent(db, item, task, now, attempt, recipient=binding["recipient"])
