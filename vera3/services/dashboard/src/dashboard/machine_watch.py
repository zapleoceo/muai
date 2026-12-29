"""Дежурный компьютера молчит дольше порога из Пульта: выдачу ведёт серверный PM, сессии компьютера узнают об этом.

Сами карточки шаг не трогает: их и так отдаёт общая очередь. Он меняет только то, к кому идти за работой."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.office import machine_leads, machine_view
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_presence import OFFLINE
from vera_shared.room.messages import add_message
from vera_shared.room.session_labels import _exclusive_labels
from vera_shared.timeutil import utc_naive_now

KIND = "office_machine_watch"
#: Дежурный без сигнала программы то появляется, то молчит: одно сообщение в час, не чаще.
REPEAT_AFTER = timedelta(hours=1)
LISTENING = timedelta(hours=1)


def _news(lead: machine_leads.Lead) -> str:
    return (f"Дежурный компьютера {lead.title} ({lead.session}) молчит больше {lead.minutes} мин. Пока он не вернётся, "
            "выдачу с этого компьютера ведёт серверный PM. Свободная карточка берётся через task_next.")


async def _recipients(s: AsyncSession, room: str, lead: machine_leads.Lead, now: datetime) -> set[str]:
    """Письмо на метку дойдёт, только если сессия уже писала в комнату. Остальным оно идёт на учётку."""
    found: set[str] = set()
    labels: dict[str, set[str]] = {}
    for session in await machine_view.sessions(s, room, lead.computer, now):
        name, agent = session["session"], session["principal"]
        if (agent.startswith("broker-") or session["presence"] == OFFLINE or now - session["heard"] > LISTENING
                or name.casefold() == lead.session.casefold()):
            continue
        if agent not in labels:
            labels[agent] = await _exclusive_labels(s, room, agent)
        found.add(name if name in labels[agent] else agent)
    return found


async def _check(s: AsyncSession, room: str, lead: machine_leads.Lead, now: datetime) -> None:
    row = await s.get(Item, (KIND, lead.computer), with_for_update=True)
    before = row.body if row and row.body.get("lead") == lead.session else {}
    silent, told_at = lead.silent(now), before.get("told_at")
    if silent == before.get("silent", False):
        return
    if silent:
        if told_at and now - datetime.fromisoformat(told_at) < REPEAT_AFTER:
            return
        for to in sorted(await _recipients(s, room, lead, now)):
            await add_message(s, room=room, from_agent="watchdog", to_agent=to, body=_news(lead),
                              message_id=f"machine-lead-{lead.computer}-{now:%Y%m%d%H%M%S%f}-{to}"[:128])
        told_at = now.isoformat()
    body = {"lead": lead.session, "silent": silent, "told_at": told_at}
    if row is None:
        s.add(Item(kind=KIND, id=lead.computer, body=body))
    else:
        row.body = body


async def check_leads() -> None:
    room, now = office_room(), utc_naive_now()
    async with get_session() as s:
        for lead in (await machine_leads.leads(s, now)).values():
            await _check(s, room, lead, now)
        await s.commit()
