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
from vera_shared.timeutil import utc_naive_now

from vera_mcp.auth import client_of
from vera_mcp.room_common import Instance
from vera_mcp.room_redact import tasks_view
from vera_mcp.short_access import short_tool
from vera_mcp.short_views import NEXT_CHARS, TITLE_CHARS, cut, filled

ROOM = "main"
NO_LEAD = "Дежурного у этого компьютера нет, выдачу ведёт серверный PM. Нет карточки: возьми верхнюю через task_next."
SELF = "Дежурный этого компьютера ты. Его сессии показывает machine_sessions. Нет карточки: возьми верхнюю через task_next."


def _advice(lead: machine_leads.Lead, own: bool, silent: bool) -> str:
    if own:
        return SELF
    if silent:
        return (f"Дежурный {lead.session} молчит больше {lead.minutes} мин, выдачу ведёт серверный PM. "
                "Нет карточки: возьми верхнюю через task_next.")
    return f"Нет карточки: возьми верхнюю через task_next или напиши дежурному: post, to={lead.session}."


async def _own_computer(principal: str, instance: str, stated: str | None) -> tuple[str | None, set[str]]:
    """Компьютер сессии и имена, под которыми её знают."""
    ident = instance.partition(SEPARATOR)[0]
    async with get_session() as s:
        inst = await s.get(RoomLeaseInstanceRow, ident)
        reg = await s.get(OfficeExecutorRow, ident)
    name = machine_leads.session_name(inst) if inst else None
    places = (stated, *(((reg.hardware or {}).get("name"), reg.machine) if reg else ()))
    names = {text.casefold() for text in (name, principal if principal.startswith("broker-") else None) if text}
    return machine_leads.computer_of(principal, places, (name, inst.label if inst else None)), names


async def duty_note(principal: str, instance: str, stated: str | None = None) -> dict[str, Any]:
    """Поле duty в ответе hello: компьютер, дежурный и что делать без карточки."""
    computer, names = await _own_computer(principal, instance, stated)
    if computer is None:
        return filled({"computer": stated, "handout": "server_pm", "no_card": NO_LEAD})
    now = utc_naive_now()
    async with get_session() as s:
        lead = (await machine_leads.leads(s, now))[computer]
    own = lead.session.casefold() in names
    silent = not own and lead.silent(now)
    return {"computer": lead.title, "lead": lead.session, "handout": "server_pm" if silent else "lead",
            "no_card": _advice(lead, own, silent)}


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
) -> dict[str, Any]:
    """Сессии твоего компьютера: метка, карточки, последний ход и когда сессия была на связи. computer показывает другой компьютер."""
    if computer is None:
        computer, _ = await _own_computer(client_of(ctx), instance or "", None)
    if computer is None:
        return {"ok": True, "sessions": [], "next": "Компьютер сессии неизвестен: передай computer в hello или сюда."}
    now = utc_naive_now()
    async with get_session() as s:
        lead = (await machine_leads.leads(s, now))[computer]
        found = await machine_view.sessions(s, ROOM, computer, now)
    return {"ok": True, "computer": lead.title, "lead": lead.session,
            "handout": "server_pm" if lead.silent(now) else "lead", "sessions": [_row(session) for session in found]}


MACHINE_TOOLS = (short_tool(machine_sessions),)
