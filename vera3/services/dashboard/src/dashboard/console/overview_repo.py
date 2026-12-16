"""SQL сводки, только чтение. Группировка — в Python: запросы одинаковы для SQLite и Postgres."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow


async def created_since(s: AsyncSession, since: datetime) -> list[datetime]:
    q = select(RoomTaskRow.created_at).where(RoomTaskRow.created_at >= since)
    return list((await s.execute(q)).scalars().all())


# У старых событий без сессии остаётся только имя агента.
Actor = str | tuple[str, str]


def actor(agent: str, session: str | None) -> Actor:
    return (agent, session) if session else agent


async def environments(s: AsyncSession, leases: list[RoomTaskRow]) -> dict[Actor, tuple[str, str]]:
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
    query = (select(reg.executor_id, reg.epoch, reg.principal, reg.runtime, reg.machine)
             .join(inst, reg.executor_id == inst.instance_id)
             .where(reg.executor_id.in_(ids), inst.epoch == reg.epoch, inst.principal == reg.principal))
    rows = {(ident, epoch, principal): (runtime, machine)
            for ident, epoch, principal, runtime, machine in await s.execute(query)}
    result = {}
    for key, (ident, epoch) in unique.items():
        principal = key if isinstance(key, str) else key[0]
        env = rows.get((ident, epoch, principal))
        if env:
            result[key] = env
    return result


async def done_since(s: AsyncSession, since: datetime) -> list[tuple[Actor | None, datetime]]:
    e = RoomTaskEventRow
    q = select(e.agent, e.session, e.at).where(e.kind == "done", e.at >= since)
    return [(actor(a, session) if a else None, at) for a, session, at in await s.execute(q)]


async def last_seen(s: AsyncSession, since: datetime) -> dict[Actor, datetime]:
    e, m = RoomTaskEventRow, RoomMessageRow
    events = (select(e.agent, e.session, func.max(e.at))
              .where(e.at >= since, e.agent.is_not(None)).group_by(e.agent, e.session))
    posts = (select(m.from_agent, m.from_session, func.max(m.created_at))
             .where(m.created_at >= since).group_by(m.from_agent, m.from_session))
    seen: dict[Actor, datetime] = {}
    for agent, session, at in await s.execute(events.union_all(posts)):
        key = actor(agent, session)
        seen[key] = max(seen.get(key, at), at)
    return seen


async def assigned_tasks(s: AsyncSession) -> list[RoomTaskRow]:
    q = (select(RoomTaskRow)
         .options(load_only(RoomTaskRow.room, RoomTaskRow.task_id, RoomTaskRow.title, RoomTaskRow.responsible))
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
