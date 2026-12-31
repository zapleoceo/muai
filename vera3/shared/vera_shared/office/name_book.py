"""Книга имён: что исполнитель сказал о себе при входе и как его показывать.

Запись переживает удаление регистрации, поэтому старые карточки сохраняют понятное имя."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.agent_names import PRINCIPALS, agent_name
from vera_shared.redact_view import redact_view
from vera_shared.room.personal import is_personal

KIND = "executor_name"
HINT_WORDS = 5
YIELD_EVERY = 200  # имён подряд: дальше поток отдаётся другим запросам
UNKNOWN = "Неизвестный исполнитель"
Facts = dict[str, str | None]


def name_key(principal: str | None, session: str | None = None) -> str:
    """Ключ книги: «учётка/метка сессии» без учёта регистра, без сессии одна учётка."""
    return f"{principal or ''}{'/' + session if session else ''}".casefold()


async def remember_name(s: AsyncSession, principal: str, session: str | None, **facts: str | None) -> None:
    """Дополняет запись в транзакции входа. Пустые сведения прежних не стирают."""
    known = {key: value for key, value in facts.items() if value}
    if not session or not known:
        return
    ident = name_key(principal, session)[:128]
    row = await s.get(Item, (KIND, ident))
    if row is None:
        s.add(Item(kind=KIND, id=ident, body=known))
    elif row.body != {**row.body, **known}:
        row.body = {**row.body, **known}


def _place(hardware: dict | None, machine: str | None) -> str | None:
    return (hardware or {}).get("name") or machine


async def remember_place(s: AsyncSession, reg: Reg) -> None:
    """Компьютер из паспорта. Метку сессии берём у самой регистрации."""
    inst = await s.get(Instance, reg.executor_id)
    session = (inst.client_info or {}).get("session") if inst else None
    await remember_name(s, reg.principal, session, place=_place(reg.hardware, reg.machine))


async def _facts(s: AsyncSession) -> dict[str, Facts]:
    """Книга, поверх неё нынешние регистрации: последний вход побеждает."""
    book: dict[str, Facts] = {ident: {**body, "label": redact_view(body.get("label") or "")} for ident, body in await s.execute(
        select(Item.id, Item.body).where(Item.kind == KIND))}
    # Только нужные столбцы: целых записей реестра тысяча, а книга читается каждым открытием Пульта.
    rows = await s.execute(select(
        Instance.principal, Instance.client_info["session"].as_string(), Instance.label, Reg.hardware["name"].as_string(), Reg.machine).outerjoin(
        Reg, (Reg.executor_id == Instance.instance_id) & (Reg.epoch == Instance.epoch)
        & (Reg.principal == Instance.principal)).order_by(Instance.last_seen_at))
    for principal, session, label, computer, machine in rows:
        if session:
            fresh = {"label": redact_view(label or ""), "place": computer or machine}
            key = name_key(principal, session)
            book[key] = {**book.get(key, {}), **{k: v for k, v in fresh.items() if v}}
    return book


def _brief(title: str) -> str:
    words = title.split()
    return " ".join(words[:HINT_WORDS]).rstrip(" ,.:;·–—-") + ("…" if len(words) > HINT_WORDS else "")


def tell_apart(names: dict[str, str], busy: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Двух работающих одновременно с одним именем различает начало названия их карточки. Пустое название не показываем."""
    held = dict(busy)
    same = defaultdict(list)
    for key in held:
        same[names.get(key)].append(key)
    return {**names, **{key: f"{name} ({_brief(held[key])})" for name, keys in same.items()
                        if name and len(keys) > 1 for key in keys if held[key]}}


async def known_names(s: AsyncSession) -> dict[str, str]:
    """Имена всех, кто встречается в карточках, журнале и сообщениях, по ключу `name_key`."""
    book = await _facts(s)
    actors = {(agent, session or None) for agent, session in await s.execute(union(
        # Повторы убирает каждая ветка: общая сортировка 160 тысяч строк шла через диск.
        select(Event.agent, Event.session).distinct(),
        select(Message.from_agent, Message.from_session).distinct(),
        select(Task.lease_holder, Task.holder_session).distinct(),
        select(Instance.principal, Instance.label))) if agent}
    names = await actor_names(book, actors)
    for key, fact in book.items():
        if key in names:
            continue
        agent, _, session = key.removeprefix("hub/").partition("/")
        names[key] = agent_name(agent, session, fact.get("label"), fact.get("place"))
    return names


async def actor_names(book: dict[str, Facts], actors: set[tuple[str, str | None]]) -> dict[str, str]:
    """Отображение известных пар учётки и сессии без повторного обхода журнала."""
    names = {key: agent_name(key) for key in PRINCIPALS}
    for n, (agent, session) in enumerate(sorted(actors, key=lambda pair: (pair[0], pair[1] or "")), 1):
        if n % YIELD_EVERY == 0:
            await asyncio.sleep(0)
        fact = book.get(name_key(agent, session)[:128], {})
        names[name_key(agent, session)] = agent_name(agent, session, fact.get("label"), fact.get("place"))
        if (alone := name_key(agent)) not in names:
            names[alone] = agent_name(agent)
    return names


def _by_text(names: dict[str, str]) -> dict[str, str]:
    """Ответственный записан одной строкой, меткой без учётки: добавляем и такие ключи.

    Если метку носят разные учётки, выбрать между ними нечем."""
    owners: dict[str, dict[str, str]] = defaultdict(dict)
    for key, name in sorted(names.items(), key=lambda pair: not pair[0].startswith("hub/")):
        principal, _, session = key.removeprefix("hub/").partition("/")
        if session:
            owners[session][principal] = name
    return {**{session: _one(set(found.values())) for session, found in owners.items()}, **names}


def _one(found: set[str]) -> str:
    return found.pop() if len(found) == 1 else UNKNOWN


async def _busy(s: AsyncSession, now: datetime) -> list[tuple[str, str]]:
    holders = await s.execute(select(Task.lease_holder, Task.holder_session, Task.title, Task.project, Task.personal).where(
        Task.lease_until > now, Task.lease_holder.is_not(None), Task.holder_session.is_not(None))
        .order_by(Task.updated_at))
    return [(name_key(row.lease_holder, row.holder_session),
             "" if is_personal(row) else redact_view(row.title or "")) for row in holders]


async def overview_name_data(s: AsyncSession, now: datetime) -> tuple[dict[str, Facts], list[tuple[str, str]]]:
    """В сводке уже есть все исполнители. Нужны только подписи и различия текущих назначений."""
    return await _facts(s), await _busy(s, now)


async def executor_names(s: AsyncSession, now: datetime) -> dict[str, str]:
    """Книга имён для экранов: ключи `name_key`, метка сессии и свободная подпись."""
    names = await known_names(s)
    names = _by_text(tell_apart(names, await _busy(s, now)))
    for text in await s.scalars(union(select(Task.responsible), select(Task.created_by), select(Task.owner))):
        if text and text.casefold() not in names:
            names[text.casefold()] = agent_name("", text)
    return names


async def shown_name(s: AsyncSession, text: str) -> str:
    """Имя для сообщения человеку. Без пояснения о текущей карточке: записанный текст не должен меняться."""
    rows = await s.execute(select(Item.id, Item.body).where(
        Item.kind == KIND, Item.id.endswith("/" + text.casefold(), autoescape=True)))
    found = {ident: agent_name(ident.removeprefix("hub/").partition("/")[0], text,
                               redact_view(body.get("label") or ""), body.get("place")) for ident, body in rows}
    return _by_text(found).get(text.casefold()) or agent_name("", text)


async def registered_name(s: AsyncSession, principal: str, session: str | None, label: str | None = None) -> str:
    """Как исполнителя увидит человек: ответ на вход."""
    row = await s.get(Item, (KIND, name_key(principal, session)[:128])) if session else None
    fact = row.body if row else {}
    return agent_name(principal, session, fact.get("label") or label, fact.get("place"))
