"""The card waits with the server queue or with its named executor, and the card says why."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import assignment, delivery_hold, pickup_backoff, private_wake
from vera_shared.office import common_pool, fitness
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event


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
    shortage = ""
    if not (chosen or exhausted or item.body.get("unanswered")) and (
            obstacle := await delivery_hold.obstacle(db, task, now)):
        shortage = f" Не хватает: {obstacle}."
    if exhausted:
        reason = pickup_backoff.reason(exhausted)
    if not chosen and is_personal(task):
        prefix = (pickup_backoff.reason(exhausted) + " " if exhausted
                  else "Получатель не подтвердил приём. " if item.body.get("unanswered") else "")
        if await private_wake.grace(db, item, task.room, now):
            reason, shortage = prefix + private_wake.REASON, ""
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
    # Sessions get busy and free all the time. The ticket keeps the current shortage, the journal only a new wait.
    steady, reason = reason, reason + shortage
    if task.responsible != keeper or item.body.get("steady", item.body.get("reason")) != steady:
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
    jobs.finish(item, "waiting_executor", target=keeper, reason=reason, steady=steady,
                due=now + timedelta(seconds=30))
    return is_canary(task.project)
