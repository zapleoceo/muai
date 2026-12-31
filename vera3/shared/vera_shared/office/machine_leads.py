"""Временное дежурство в пределах одного подключения. Карточек и допусков не меняет."""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Select, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.agent_names import place_title
from vera_shared.office.live_signal import last_heard
from vera_shared.office.pm_presence import listening_at, presence
from vera_shared.room.lease_check import verified_for_update
from vera_shared.room.lease_keys import DUTY_KEY, SESSION_KEY
from vera_shared.room.personal import DOT, DOT_ACCOUNTS
from vera_shared.timeutil import utc_naive_now

KIND = "office_machine_lead"
RULE_KIND, SILENCE = "office_machine_rule", "silence"
#: Максимальное молчание в Офисе, даже если программа продолжает слать пульс.
SILENT_MINUTES = 30
MAX_SILENT_MINUTES = 24 * 60
MAX_SESSION = 128
ACER, ASUS, SERVER = "acer", "asus", "server"
TITLES = {ACER: "Acer", ASUS: "Asus", SERVER: "Сервер"}
_PLACES = {"Acer": ACER, "Asus": ASUS, "Hetzner": SERVER}
# Эти компьютеры называют себя именем Windows или моделью, а не маркой.
_ALIASES = ((ASUS, re.compile(r"zenbook|desktop-916pled", re.I)), (ACER, re.compile(r"\bsfg14", re.I)))
# В метке сессии слова склеены подчёркиванием: claude_acer_qa.
_IN_LABEL = re.compile(r"(?:^|[^a-z])(acer|asus)(?:$|[^a-z])", re.I)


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


async def silent_minutes(s: AsyncSession) -> int:
    row = await s.get(Item, (RULE_KIND, SILENCE))
    return row.body["minutes"] if row else SILENT_MINUTES


class Lead(NamedTuple):
    computer: str
    session: str
    instance_id: str
    epoch: int
    heard: datetime
    until: datetime


def _current(inst: Instance, reg: Reg | None, now: datetime, minutes: int) -> Lead | None:
    info = inst.client_info or {}
    computer, name = computer_of_row(inst, reg), session_name(inst)
    if not computer or not name or not reg or (reg.epoch, reg.principal) != (inst.epoch, inst.principal):
        return None
    if reg.status in {"disabled", "offline", "sleeping"}:
        return None
    seen, room = seen_at(inst, reg), flags.text("OFFICE_ROOM")
    # Работающая программа подтверждает соединение, но не заменяет обход Офиса.
    contact = max(seen, listening_at(info, inst.epoch, room, now) or seen)
    until = contact + timedelta(minutes=minutes)
    state = presence(info, inst.epoch, reg.status, seen, now, room=room,
                     server=inst.principal.startswith("broker-"))
    if state.alive and state.until and now < until:
        return Lead(computer, name, inst.instance_id, inst.epoch, last_heard(info, contact), min(state.until, until))
    return None


def _binding(lead: Lead) -> dict[str, str | int]:
    return {"computer": lead.computer, "session": lead.session, "epoch": lead.epoch}


def release(inst: Instance) -> None:
    inst.client_info = {key: value for key, value in (inst.client_info or {}).items() if key != DUTY_KEY}


async def expire_before_contact(s: AsyncSession, inst: Instance, now: datetime) -> None:
    """Поздний пульс не возвращает дежурство, даже если сторож ещё не прошёл."""
    if mark := (inst.client_info or {}).get(DUTY_KEY):
        lead = _current(inst, await s.get(Reg, inst.instance_id), now, await silent_minutes(s))
        if not lead or mark != _binding(lead):
            release(inst)


def _rows() -> Select[tuple[Instance, Reg]]:
    return select(Instance, Reg).outerjoin(Reg, Reg.executor_id == Instance.instance_id)


async def candidates(s: AsyncSession, now: datetime) -> dict[str, list[Lead]]:
    minutes = await silent_minutes(s)
    found: dict[str, list[Lead]] = {computer: [] for computer in TITLES}
    for inst, reg in await s.execute(_rows()):
        if lead := _current(inst, reg, now, minutes):
            found[lead.computer].append(lead)
    return found


async def leads(s: AsyncSession, now: datetime, *, expired: list[tuple[str, str]] | None = None) -> dict[str, Lead]:
    """Только действующие назначения. Сторож забирает истёкшие под блокировкой."""
    query = _rows().where(Instance.client_info[DUTY_KEY]["computer"].as_string().is_not(None))
    if expired is not None:
        query = query.order_by(Instance.instance_id).with_for_update(of=Instance, skip_locked=True)
    minutes, found = await silent_minutes(s), {}
    for inst, reg in await s.execute(query):
        mark = inst.client_info[DUTY_KEY]
        # A contact might have committed between the watchdog tick and this row lock.
        lead = _current(inst, reg, max(now, utc_naive_now()) if expired is not None else now, minutes)
        if lead and mark == _binding(lead):
            found[lead.computer] = lead
        elif expired is not None:
            expired.append((mark["computer"], mark["session"]))
            release(inst)
    return found


async def assign(computer: str | None, session: str | None, *, actor: tuple[str, str] | None = None) -> str:
    """Пульт выбирает живую сессию. DOT может взять и снять только своё дежурство."""
    async with get_session() as s:
        # В том числе первый выбор, когда блокировать прежнее назначение ещё нечем.
        if s.get_bind().dialect.name == "postgresql":
            await s.execute(sql_text("SELECT pg_advisory_xact_lock(hashtextextended('office_machine_lead', 0))"))
        own = None
        if actor:
            principal, handle = actor
            own = await verified_for_update(s, principal, handle)
            if principal not in DOT_ACCOUNTS or (own.client_info or {}).get(SESSION_KEY) != DOT:
                raise ValueError("Менять дежурство в Офисе может только DOT.")
            here = computer_of_row(own, await s.get(Reg, own.instance_id))
            if computer is not None and computer != here:
                raise ValueError("Дежурство доступно только на своём компьютере.")
            computer = here
        if not computer or computer not in TITLES:
            raise ValueError("Компьютер неизвестен.")
        query = _rows().where(Instance.client_info[DUTY_KEY]["computer"].as_string() == computer)
        minutes = await silent_minutes(s)
        for previous, profile in await s.execute(query.order_by(Instance.instance_id).with_for_update(of=Instance)):
            current = _current(previous, profile, utc_naive_now(), minutes)
            if own and previous.instance_id != own.instance_id:
                if current and _binding(current) == previous.client_info[DUTY_KEY]:
                    raise ValueError("На компьютере уже есть другой дежурный.")
                if not session:
                    continue
            release(previous)
        if session:
            if own:
                target = own
            else:
                matches = [lead for lead in (await candidates(s, utc_naive_now()))[computer]
                           if lead.session.casefold() == session.casefold()]
                if len(matches) != 1:
                    raise ValueError("Выберите одну живую сессию этого компьютера.")
                target = await s.get(Instance, matches[0].instance_id, with_for_update=True, populate_existing=True)
                if not target or target.epoch != matches[0].epoch:
                    raise ValueError("Сессия завершилась.")
            reg = await s.get(Reg, target.instance_id, populate_existing=True)
            lead = _current(target, reg, utc_naive_now(), minutes)
            if not lead or lead.computer != computer or lead.session.casefold() != session.casefold():
                raise ValueError("Сессия недоступна.")
            target.client_info = {**(target.client_info or {}), DUTY_KEY: _binding(lead)}
        return computer


async def set_silent_minutes(minutes: int) -> None:
    """Порог молчания, один на все компьютеры."""
    if not 1 <= minutes <= MAX_SILENT_MINUTES:
        raise ValueError(f"minutes must be 1..{MAX_SILENT_MINUTES}")
    body = {"minutes": minutes}
    async with get_session() as s:
        row = await s.get(Item, (RULE_KIND, SILENCE), with_for_update=True)
        if row is None:
            s.add(Item(kind=RULE_KIND, id=SILENCE, body=body))
        else:
            row.body = body
        await s.commit()
