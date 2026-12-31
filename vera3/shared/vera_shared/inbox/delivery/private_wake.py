"""An account notice wakes DOT, while the usual authenticated Room poll proves availability."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.office import pm_executor_profiles, pm_reach
from vera_shared.office.registry import registry_repo
from vera_shared.room.event_outbox import DOT, accepts_account_notice
from vera_shared.room.messages import add_message
from vera_shared.room.personal import private_recipient

GRACE = timedelta(minutes=1)
_UNTIL = "dot_wake_until"
_AUTHOR = "office_dashboard"
_PREFIX = "dot-office-wake-"
REASON = "Сигнал DOT поставлен в очередь. Диспетчер ждёт подтверждённую сессию Офиса."


async def _listener(db: AsyncSession, room: str, now: datetime) -> bool:
    known = await pm_executor_profiles.profiles(db, now, unknown=True)
    if not any(private_recipient(principal, name) for principal, name, _ in known.values()):
        return False
    regs = {row.executor_id: row for row in await registry_repo.current_executors(db)}
    heard = await pm_reach.listeners(db, room, now, known, regs)
    return any(private_recipient(principal, name) for name, principal in heard)


async def grace(db: AsyncSession, item: Item, room: str, now: datetime) -> bool:
    """Give one brief grace window to this ticket, reusing any fresh signal for the room."""
    if until := item.body.get(_UNTIL):
        return now < datetime.fromisoformat(until)
    if not await accepts_account_notice(db, room, DOT, "info") or await _listener(db, room, now):
        return False
    last = select(Message.id, Message.created_at).where(
        Message.room == room, Message.from_agent == _AUTHOR, Message.to_agent == DOT,
        Message.message_id.startswith(_PREFIX, autoescape=True)).order_by(Message.id.desc()).limit(1)
    previous = (await db.execute(last)).first()
    deadline = previous.created_at + GRACE if previous else now
    if deadline <= now:
        # One predecessor gives the same id to concurrent tickets, even at a minute boundary.
        try:
            async with db.begin_nested():
                await add_message(db, room=room, message_id=f"{_PREFIX}{previous.id if previous else 0}",
                                  from_agent=_AUTHOR, to_agent=DOT, status="info",
                                  body="Проверьте Офис через свой подтверждённый экземпляр.")
        except IntegrityError:
            current = (await db.execute(last)).first()
            if current is None or previous is not None and current.id == previous.id:
                raise
            deadline = current.created_at + GRACE
        else:
            deadline = now + GRACE
    item.body = {**item.body, _UNTIL: deadline.isoformat()}
    return now < deadline
