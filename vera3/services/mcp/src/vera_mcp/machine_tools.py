"""Дежурный компьютера: кого называет `hello` и какие сессии он видит. Допуск и выдачу это не меняет."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp.server.mcpserver import Context
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import machine_leads, machine_view
from vera_shared.room.lease_check import SEPARATOR
from vera_shared.room.personal import DOT
from vera_shared.timeutil import utc_naive_now

from vera_mcp.auth import client_of
from vera_mcp.room_common import Instance
from vera_mcp.room_redact import tasks_view
from vera_mcp.short_access import short_tool
from vera_mcp.short_views import NEXT_CHARS, TITLE_CHARS, cut, filled

ROOM = "main"
NO_LEAD = "Дежурного у этого компьютера нет, выдачу ведёт серверный PM. Нет карточки: возьми верхнюю через task_next."
SELF = "Дежурный этого компьютера ты. Его сессии показывает machine_sessions. Нет карточки: возьми верхнюю через task_next."


async def _own_computer(principal: str, instance: str, stated: str | None) -> str | None:
    """Компьютер сессии."""
    ident = instance.partition(SEPARATOR)[0]
    async with get_session() as s:
        inst = await s.get(RoomLeaseInstanceRow, ident)
        reg = await s.get(OfficeExecutorRow, ident)
    name = machine_leads.session_name(inst) if inst else None
    places = (stated, *(((reg.hardware or {}).get("name"), reg.machine) if reg else ()))
    return machine_leads.computer_of(principal, places, (name, inst.label if inst else None))


async def duty_note(principal: str, instance: str, stated: str | None = None) -> dict[str, Any]:
    """Поле duty в ответе hello: компьютер, дежурный и что делать без карточки."""
    computer = await _own_computer(principal, instance, stated)
    if computer is None:
        return filled({"computer": stated, "handout": "server_pm", "no_card": NO_LEAD})
    now = utc_naive_now()
    async with get_session() as s:
        lead = (await machine_leads.leads(s, now)).get(computer)
    title = machine_leads.TITLES[computer]
    if not lead:
        return {"computer": title, "handout": "server_pm", "no_card": NO_LEAD}
    own = lead.instance_id == instance.partition(SEPARATOR)[0]
    advice = f"Нет карточки: возьми верхнюю через task_next или напиши дежурному: post, to={lead.session}."
    return {"computer": title, "lead": lead.session, "handout": "lead", "no_card": SELF if own else advice}


def _at(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def _row(session: dict[str, Any]) -> dict[str, Any]:
    cards = [filled({"task_id": card["task_id"], "title": cut(card["title"], TITLE_CHARS), "status": card["status"],
                     "progress_at": _at(card["last_progress_at"]),
                     "progress": cut(card["last_progress_text"], NEXT_CHARS)}) for card in tasks_view(session["cards"])]
    return filled({"session": session["session"], "agent": session["principal"], "presence": session["presence"],
                   "heard_at": _at(session["heard"]), "cards": cards})


async def machine_sessions(
    ctx: Context, instance: Instance = None, computer: Literal["acer", "asus", "server"] | None = None,
    duty: Literal["take", "release"] | None = None,
) -> dict[str, Any]:
    """Сессии компьютера, карточки и последний ход. Только DOT по прямому поручению владельца на своём компьютере может взять временное дежурство (duty=take) или снять своё (release)."""
    if duty:
        if not instance:
            return {"ok": False, "reason": "Нужен свой instance."}
        try:
            computer = await machine_leads.assign(computer, DOT if duty == "take" else None,
                                                  actor=(client_of(ctx), instance))
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}
    if computer is None:
        computer = await _own_computer(client_of(ctx), instance or "", None)
    if computer is None:
        return {"ok": True, "sessions": [], "next": "Компьютер сессии неизвестен: передай computer в hello или сюда."}
    now = utc_naive_now()
    async with get_session() as s:
        lead = (await machine_leads.leads(s, now)).get(computer)
        found = await machine_view.sessions(s, ROOM, computer, now)
    return {"ok": True, "computer": machine_leads.TITLES[computer], "lead": lead.session if lead else None,
            "handout": "lead" if lead else "server_pm", "sessions": [_row(session) for session in found]}


MACHINE_TOOLS = (short_tool(machine_sessions),)
