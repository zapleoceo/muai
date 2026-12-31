"""Снять истёкшее дежурство и один раз подсказать живым сессиям, куда идти за работой."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.office import machine_leads, machine_view
from vera_shared.office.intake_common import office_room
from vera_shared.office.live_signal import FREE, WORKING
from vera_shared.room.messages import add_message
from vera_shared.room.session_labels import _exclusive_labels
from vera_shared.timeutil import utc_naive_now

KIND = "office_machine_watch"
REPEAT_AFTER = timedelta(hours=1)


async def _recipients(s: AsyncSession, room: str, computer: str, former: str, now: datetime) -> set[str]:
    """Письмо на метку дойдёт, только если сессия уже писала в комнату. Остальным оно идёт на учётку."""
    found: set[str] = set()
    labels: dict[str, set[str]] = {}
    for session in await machine_view.sessions(s, room, computer, now):
        name, agent = session["session"], session["principal"]
        if (agent.startswith("broker-") or session["presence"] not in (FREE, WORKING)
                or name.casefold() == former.casefold()):
            continue
        if agent not in labels:
            labels[agent] = await _exclusive_labels(s, room, agent)
        found.add(name if name in labels[agent] else agent)
    return found


async def _check(s: AsyncSession, room: str, computer: str, former: str, now: datetime) -> None:
    row = await s.get(Item, (KIND, computer), with_for_update=True)
    told_at = row.body.get("told_at") if row else None
    if told_at and now - datetime.fromisoformat(told_at) < REPEAT_AFTER:
        return
    news = (f"Дежурство {former} на компьютере {machine_leads.TITLES[computer]} завершено. "
            "Выдачу ведёт серверный PM. Свободная карточка берётся через task_next.")
    for to in sorted(await _recipients(s, room, computer, former, now)):
        await add_message(s, room=room, from_agent="watchdog", to_agent=to, body=news,
                          message_id=f"machine-lead-{computer}-{now:%Y%m%d%H%M%S%f}-{to}"[:128])
    body = {"lead": former, "silent": True, "told_at": now.isoformat()}
    if row is None:
        s.add(Item(kind=KIND, id=computer, body=body))
    else:
        row.body = body


async def check_leads() -> None:
    room, now = office_room(), utc_naive_now()
    async with get_session() as s:
        expired: list[tuple[str, str]] = []
        active = await machine_leads.leads(s, now, expired=expired)
        for computer, former in expired:
            if computer not in active:
                await _check(s, room, computer, former, now)
        await s.commit()
