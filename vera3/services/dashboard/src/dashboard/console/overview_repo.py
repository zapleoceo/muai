"""SQL сводки, только чтение. Группировка — в Python: запросы одинаковы для SQLite и Postgres."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.redact_view import redact_view
from vera_shared.room.lease_instances import SESSION_KEY
from vera_shared.timeutil import utc_naive_now

from dashboard.console.overview_contracts import TaskBrief
from dashboard.console.passport_view import passport_view
from dashboard.console.registrations import (
    display_text,
    registration_reference,
    visible_name,
)


def task_brief(row: RoomTaskRow) -> TaskBrief | None:
    if row.lease_until is None or row.status not in {"in_progress", "blocked"}:
        return None
    project = (row.project or "").casefold()
    if project in {"office", "vera", "muai", "academy"}:
        title = redact_view(row.title or "")
        prefix, _, subject = title.partition(" · ")
        if subject and prefix.casefold() in {"офис", "вера", "vera", "office", "muai"}:
            title = subject
        words = [word for word in title.split() if word.strip("·–—-:,.")]
        label = " ".join(words[:3]) or "Задача Офиса"
    else:
        label = {"personal": "Личная задача", "family": "Семейная задача"}.get(project, "Задача проекта")
    return TaskBrief(room=row.room, task_id=row.task_id, label=label, lease_until=row.lease_until)


async def created_since(s: AsyncSession, since: datetime) -> list[datetime]:
    q = select(RoomTaskRow.created_at).where(RoomTaskRow.created_at >= since)
    return list((await s.execute(q)).scalars().all())


# У старых событий без сессии остаётся только имя агента.
Actor = str | tuple[str, str]


def actor(agent: str, session: str | None) -> Actor:
    return (agent, session) if session else agent


async def environments(s: AsyncSession, leases: list[RoomTaskRow]) -> dict[Actor, tuple[str, str, str]]:
    """Только однозначная связь действующей аренды с экземпляром и его эпохой."""
    bindings: dict[Actor, set[tuple[str | None, int | None]]] = {}
    for lease in leases:
        if lease.lease_holder:
            key = actor(lease.lease_holder, lease.holder_session)
            bindings.setdefault(key, set()).add((lease.holder_instance, lease.holder_epoch))
    unique = {key: next(iter(items)) for key, items in bindings.items() if len(items) == 1}
    ids = {ident for ident, epoch in unique.values() if ident and epoch}
    if not ids:
        return {}
    reg = OfficeExecutorRow
    inst = RoomLeaseInstanceRow
    # Сверяем весь набор аренд участника и его окружение одним запросом.
    old = {(actor(r.lease_holder, r.holder_session), r.room, r.task_id,
            r.fencing_token, r.holder_instance, r.holder_epoch)
           for r in leases if r.lease_holder}
    t = RoomTaskRow
    query = (select(t.lease_holder, t.holder_session, t.room, t.task_id,
                    t.fencing_token, t.holder_instance, t.holder_epoch,
                    reg.runtime, reg.machine, inst.instance_id)
             .select_from(t)
             .outerjoin(reg, (reg.executor_id == t.holder_instance)
                        & (reg.epoch == t.holder_epoch) & (reg.principal == t.lease_holder))
             .outerjoin(inst, (reg.executor_id == inst.instance_id)
                        & (inst.epoch == reg.epoch) & (inst.principal == reg.principal))
             .where(t.lease_holder.is_not(None), t.lease_until > utc_naive_now(),
                    t.status.notin_(("done", "cancelled"))))
    current = set()
    result = {}
    for agent, session, room, task, fence, ident, epoch, runtime, machine, bound in await s.execute(query):
        key = actor(agent, session)
        current.add((key, room, task, fence, ident, epoch))
        if bound and epoch and unique.get(key) == (ident, epoch):
            result[key] = runtime, machine, registration_reference(bound, epoch)
    for changed in old ^ current:
        result.pop(changed[0], None)
    return result


def name_key(agent: str, session: str | None) -> tuple[str, str]:
    return agent, (session or "").casefold()


async def display_names(s: AsyncSession, since: datetime) -> dict[tuple[str, str], str]:
    """Имя для показа по принципалу и сессии: побеждает последний вход."""
    i, reg = RoomLeaseInstanceRow, OfficeExecutorRow
    q = (select(i.principal, i.label, i.client_info, reg)
         .outerjoin(reg, (reg.executor_id == i.instance_id) & (reg.epoch == i.epoch)
                    & (reg.principal == i.principal))
         .where(i.label.is_not(None), i.last_seen_at >= since).order_by(i.last_seen_at))
    names: dict[tuple[str, str], str] = {}
    for principal, label, info, row in await s.execute(q):
        if own := display_text(label):
            names[name_key(principal, (info or {}).get(SESSION_KEY))] = visible_name(
                own, info, row, passport_view(row))
    return names


async def done_since(s: AsyncSession, since: datetime) -> list[tuple[Actor | None, datetime]]:
    e = RoomTaskEventRow
    q = select(e.agent, e.session, e.at).where(e.kind == "done", e.at >= since)
    return [(actor(a, session) if a else None, at) for a, session, at in await s.execute(q)]


async def last_seen(s: AsyncSession, since: datetime) -> dict[Actor, datetime]:
    e, m, t = RoomTaskEventRow, RoomMessageRow, RoomTaskRow
    events = (select(e.agent, e.session, func.max(e.at))
              .where(e.at >= since, e.agent.is_not(None)).group_by(e.agent, e.session))
    posts = (select(m.from_agent, m.from_session, func.max(m.created_at))
             .where(m.created_at >= since).group_by(m.from_agent, m.from_session))
    # Empty lease renewals leave no event, only this mark of the current holder.
    holders = (select(t.lease_holder, t.holder_session, func.max(t.holder_seen_at))
               .where(t.holder_seen_at >= since, t.lease_holder.is_not(None))
               .group_by(t.lease_holder, t.holder_session))
    seen: dict[Actor, datetime] = {}
    for agent, session, at in await s.execute(events.union_all(posts, holders)):
        key = actor(agent, session)
        seen[key] = max(seen.get(key, at), at)
    return seen


async def assigned_tasks(s: AsyncSession) -> list[RoomTaskRow]:
    q = (select(RoomTaskRow)
         .options(load_only(RoomTaskRow.room, RoomTaskRow.task_id, RoomTaskRow.title, RoomTaskRow.responsible,
                            RoomTaskRow.lease_holder, RoomTaskRow.lease_until))
         .where(RoomTaskRow.status.notin_(("done", "cancelled")), RoomTaskRow.responsible.is_not(None))
         .order_by(RoomTaskRow.updated_at.desc()))
    return list((await s.execute(q)).scalars().all())


async def writer_kinds(s: AsyncSession, since: datetime) -> dict[str, frozenset[str]]:
    """Все явные роды автора у каждого имени за окно; имена только со строками до 079 — не здесь."""
    ev = RoomTaskEventRow
    q = (select(ev.agent, ev.source_kind)
         .where(ev.at >= since, ev.agent.is_not(None), ev.source_kind.is_not(None))
         .distinct())
    kinds: dict[str, set[str]] = {}
    for agent, kind in (await s.execute(q)).all():
        kinds.setdefault(agent, set()).add(kind)
    return {agent: frozenset(found) for agent, found in kinds.items()}


async def current_sessions(s: AsyncSession) -> dict[Actor, tuple[str, datetime]]:
    """Only explicit session bindings. Ambiguous or absent identities prove nothing."""
    inst = RoomLeaseInstanceRow
    query = select(inst.principal, inst.client_info["session"].as_string(), inst.instance_id, inst.epoch, inst.created_at).where(
        inst.client_info["session"].as_string().is_not(None))
    matches = {}
    for principal, session, ident, epoch, started in await s.execute(query):
        if session:
            key = actor(principal, session)
            matches[key] = (registration_reference(ident, epoch), started) if key not in matches else None
    return {key: value for key, value in matches.items() if value}
