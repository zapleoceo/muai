"""Дежурный компьютера: одна сессия, к которой идут остальные сессии этого же компьютера.

Дежурство никому ничего не запрещает. Пока дежурный молчит, выдачу с его компьютера ведёт серверный PM."""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.agent_names import place_title
from vera_shared.office.live_signal import last_heard
from vera_shared.room.lease_keys import SESSION_KEY

KIND = "office_machine_lead"
RULE_KIND, SILENCE = "office_machine_rule", "silence"
#: Дежурный обходит Офис раз в 20 минут, порог короче объявлял бы живого молчащим.
SILENT_MINUTES = 30
MAX_SILENT_MINUTES = 24 * 60
MAX_SESSION = 128
ACER, ASUS, SERVER = "acer", "asus", "server"
TITLES = {ACER: "Acer", ASUS: "Asus", SERVER: "Сервер"}
#: Серверный исполнитель метки не имеет, его называет учётка.
DEFAULTS = {ACER: "claude_acer_agents_logic", ASUS: "Asus_astra", SERVER: "broker-claude"}
_PLACES = {"Acer": ACER, "Asus": ASUS, "Hetzner": SERVER}
# Эти компьютеры называют себя именем Windows или моделью, а не маркой.
_ALIASES = ((ASUS, re.compile(r"zenbook|desktop-916pled", re.I)), (ACER, re.compile(r"\bsfg14", re.I)))
# В метке сессии слова склеены подчёркиванием: claude_acer_qa.
_IN_LABEL = re.compile(r"(?:^|[^a-z])(acer|asus)(?:$|[^a-z])", re.I)


class Lead(NamedTuple):
    computer: str
    session: str
    heard: datetime | None = None
    minutes: int = SILENT_MINUTES

    def silent(self, now: datetime) -> bool:
        """Ни разу не входивший дежурный тоже молчит."""
        return self.heard is None or now - self.heard > timedelta(minutes=self.minutes)

    @property
    def title(self) -> str:
        return TITLES[self.computer]


def _named(text: str) -> str | None:
    place = place_title(text)
    if place == "Облако":
        return ""
    return _PLACES.get(place) or next((key for key, mark in _ALIASES if mark.search(text)), None)


def computer_of(principal: str, places: Iterable[str | None], labels: Iterable[str | None] = ()) -> str | None:
    """Компьютер из паспорта, без него из метки сессии. У облака и незнакомого компьютера дежурного нет."""
    if principal.startswith("broker-"):
        return SERVER
    for text in places:
        if text and (found := _named(text)) is not None:
            return found or None
    for text in labels:
        if text and (match := _IN_LABEL.search(text)):
            return match[1].casefold()
    return None


def session_name(inst: Instance) -> str | None:
    """Имя, по которому сессию знают в Офисе."""
    return (inst.client_info or {}).get(SESSION_KEY) or inst.label


def computer_of_row(inst: Instance, reg: Reg | None) -> str | None:
    places = ((reg.hardware or {}).get("name"), reg.machine) if reg else ()
    return computer_of(inst.principal, places, (session_name(inst), inst.label))


def seen_at(inst: Instance, reg: Reg | None) -> datetime:
    """Серверный исполнитель в комнату не обращается: его пульс пишется только в реестр."""
    if reg and inst.principal.startswith("broker-"):
        return max(inst.last_seen_at, reg.last_seen_at)
    return inst.last_seen_at


async def assigned(s: AsyncSession) -> dict[str, str]:
    """Дежурный каждого компьютера: выбор владельца, без него начальное значение."""
    saved = {ident: body.get("session") for ident, body in await s.execute(
        select(Item.id, Item.body).where(Item.kind == KIND))}
    return {computer: saved.get(computer) or session for computer, session in DEFAULTS.items()}


async def silent_minutes(s: AsyncSession) -> int:
    row = await s.get(Item, (RULE_KIND, SILENCE))
    return row.body["minutes"] if row else SILENT_MINUTES


async def leads(s: AsyncSession, now: datetime) -> dict[str, Lead]:
    """Дежурные и время их последнего обращения. Из нескольких входов одной метки важен самый свежий."""
    names, minutes = await assigned(s), await silent_minutes(s)
    wanted: dict[str, list[str]] = {}
    for computer, session in names.items():
        wanted.setdefault(session.casefold(), []).append(computer)
    heard: dict[str, datetime] = {}
    for inst, reg in await s.execute(select(Instance, Reg).outerjoin(
            Reg, (Reg.executor_id == Instance.instance_id) & (Reg.principal == Instance.principal))):
        server = inst.principal if inst.principal.startswith("broker-") else None
        own = {name.casefold() for name in (session_name(inst), server) if name}
        for computer in {c for name in own for c in wanted.get(name, ())}:
            at = min(last_heard(inst.client_info, seen_at(inst, reg)), now)
            heard[computer] = max(heard.get(computer, at), at)
    return {computer: Lead(computer, session, heard.get(computer), minutes) for computer, session in names.items()}


async def assign(computer: str, session: str) -> None:
    """Выбор владельца в Пульте."""
    if computer not in DEFAULTS:
        raise ValueError(f"unknown computer: {computer}")
    await _save(KIND, computer, {"session": session})


async def set_silent_minutes(minutes: int) -> None:
    """Порог молчания, один на все компьютеры."""
    if not 1 <= minutes <= MAX_SILENT_MINUTES:
        raise ValueError(f"minutes must be 1..{MAX_SILENT_MINUTES}")
    await _save(RULE_KIND, SILENCE, {"minutes": minutes})


async def _save(kind: str, ident: str, body: dict[str, str | int]) -> None:
    async with get_session() as s:
        row = await s.get(Item, (kind, ident), with_for_update=True)
        if row is None:
            s.add(Item(kind=kind, id=ident, body=body))
        else:
            row.body = body
        await s.commit()
