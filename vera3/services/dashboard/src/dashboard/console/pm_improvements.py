"""An executor lacks what he should have: PM opens the card that fixes it, and the stopped card waits for that one."""
from __future__ import annotations

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.office.full_brief import NEXT_ACTION_MAX
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.office.pm_recovery import stopped
from vera_shared.redact_view import redact_view
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_cancel import apply_cancel
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import MAX_DEPENDS_ON
from vera_shared.room.task_open import open_in_session
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

PREFIX = "pm-lack-"
CANCELLED_RECHECK = "pm_improvement_cancelled"
MAX_LACK = 1000
_SOURCE = "room_task:"
_RIGHTS = ("Выдачу прав, деньги и сообщения людям решает владелец: если без этого нельзя, задайте ему один вопрос "
           "в этой карточке.")


def may_open(task: Task) -> bool:
    """The card of an improvement does not open another one: its own block is a question."""
    return not task.task_id.startswith(PREFIX) and len(task.depends_on or ()) < MAX_DEPENDS_ON


async def open_ones(db: AsyncSession, project: str | None) -> dict[str, str]:
    rows = await db.execute(select(Task.task_id, Task.title).where(
        Task.room == office_room(), Task.project == project, Task.task_id.startswith(PREFIX, autoescape=True),
        Task.status.not_in(FINAL_STATUSES)).order_by(Task.task_id))
    return dict(rows.tuples().all())


def _step(task_id: str, lack: str, reason: str) -> str:
    """The reason takes the room that is left: a longer text is refused and the card never opens."""
    head = f"Исполнителю карточки {task_id} не хватает: {lack[:MAX_LACK]}\nПричина остановки: "
    tail = ("\nСделать так, чтобы это было у исполнителей и дальше, а не только для одной карточки. "
            f"Готово, когда {task_id} можно продолжить, и это проверено. {_RIGHTS}")
    return head + reason[:NEXT_ACTION_MAX - len(head) - len(tail)] + tail


async def link(db: AsyncSession, task: Task, block: int, ref: str, lack: str, reason: str) -> str:
    """Under the lock of the stopped card. `pm_recovery.recover` returns it once the improvement is done."""
    key = ref or f"{PREFIX}{block}"
    if not ref:
        lack = redact_view(lack)
        await open_in_session(
            db, room=task.room, task_id=key, agent=pm_engine.PM, title=f"Доработка: {lack}"[:200],
            project=task.project, priority=task.priority, auto_pickup=True, responsible=PM_WAITING_ASSIGNEE,
            next_action=_step(task.task_id, lack, redact_view(reason)),
            refs=[{"kind": "source", "ref": f"{_SOURCE}{task.task_id}"}])
    now = utc_naive_now()
    task.depends_on = [*(task.depends_on or ()), *([] if key in (task.depends_on or ()) else [key])]
    task.updated_at = now
    await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token,
                       text=f"PM завёл доработку {key}. Карточка вернётся в очередь, когда доработка будет готова."
                       if not ref else f"Нехватку уже устраняет доработка {key}. Карточка вернётся в очередь после неё.",
                       data={"action": "pm_improvement", "card": key})
    # The text is the contract of `pm_recovery`: the last block names its own dependency.
    await record_event(db, room=task.room, task_id=task.task_id, kind="blocked", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token, text=f"depends_on={key}", at=now)
    return key


async def withdraw_unneeded(db: AsyncSession) -> None:
    """An improvement goes with the cards that needed it. Its running executor stops when the lease is gone."""
    for lack in list(await db.scalars(select(Task).where(
            Task.room == office_room(), Task.task_id.startswith(PREFIX, autoescape=True),
            Task.status.not_in(FINAL_STATUSES)).order_by(Task.task_id).with_for_update())):
        source = next((ref["ref"].removeprefix(_SOURCE) for ref in lack.refs or ()
                       if str(ref.get("ref")).startswith(_SOURCE)), "")
        needed = [card for card in await db.scalars(select(Task).where(Task.room == lack.room, or_(
            Task.task_id == source, cast(Task.depends_on, String).contains(lack.task_id, autoescape=True))))
            if card.task_id == source or lack.task_id in card.depends_on]
        if needed and all(card.status in FINAL_STATUSES for card in needed):
            await apply_cancel(db, lack, agent=pm_engine.PM, fencing_token=lack.fencing_token,
                               reason=f"Доработка больше не нужна: {', '.join(card.task_id for card in needed)} уже закрыты.")


async def cancelled(db: AsyncSession, task: Task, last: Event) -> Task | None:
    """The cancelled improvement that the last block of the card names. It never becomes done."""
    key = (last.text or "").removeprefix("depends_on=")
    if last.agent != pm_engine.PM or key == last.text or key not in (task.depends_on or ()):
        return None
    lack = await db.get(Task, (task.room, key))
    return lack if lack and lack.status == "cancelled" else None


async def read_again(db: AsyncSession, task: Task, link_event: int) -> None:
    """Keep the original blocker available without copying another card's contents."""
    original = await db.scalar(select(Event.text).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.id < link_event,
        Event.agent != pm_engine.PM, stopped(Event),
    ).order_by(Event.id.desc()).limit(1))
    text = "Связанная доработка отменена. Уточните, что осталось выполнить в исходной карточке."
    if original:
        text += f"\nИсходная причина остановки: {redact_view(original)[:MAX_LACK]}"
    await record_event(db, room=task.room, task_id=task.task_id, kind="blocked", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token, text=text,
                       data={"action": CANCELLED_RECHECK, "link_event": link_event})
