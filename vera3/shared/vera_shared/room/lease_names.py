"""Имена экземпляров внутри principal: метка сессии, подпись и их блокировки.

Метка сессии закреплена за одним экземпляром, пока он не замолчит на сутки (name_takeover). Подпись входу не мешает, но без сессии служит
адресом, поэтому занятая не записывается. Блокировки берутся в одном порядке: сессия, затем подпись.
"""
from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.lease_keys import SESSION_KEY, _stored_session
from vera_shared.timeutil import utc_naive_now

#: Audit kind of the owner's release of a name (console session_release).
NAME_FREED = "session_freed"


class RegistrationConflict(ValueError):
    """A named session already exists. Only its own handle can resume it."""


async def _lock_session(s: AsyncSession, principal: str, key: str) -> None:
    if s.get_bind().dialect.name == "postgresql":
        await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                        {"key": f"room-executor-session:{principal}:{key}"})


async def _lock_label(s: AsyncSession, principal: str, key: str) -> None:
    if s.get_bind().dialect.name == "postgresql":
        await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                        {"key": f"room-name:{principal}:{key}"})


async def lock_names(s: AsyncSession, principal: str, session: str | None, label: str | None) -> None:
    """The locks of a registration under these names, in the same order."""
    if session:
        await _lock_session(s, principal, session.casefold())
    if label and label.strip():
        await _lock_label(s, principal, " ".join(label.casefold().split()))


async def _own_label(s: AsyncSession, principal: str, label: str | None, session: str | None,
                     own: str | None = None, *, legacy: bool = False) -> str | None:
    """A name never refuses an entry. Without a session the label is an address, so a taken one is not stored."""
    taken = not session and label and label.strip() and await _label_taken(s, principal, label, own, legacy=legacy)
    return None if taken else label


async def _label_taken(s: AsyncSession, principal: str, label: str, own: str | None, *, legacy: bool) -> bool:
    from datetime import timedelta

    from sqlalchemy import exists, or_

    from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
    from vera_shared.db.models_room import RoomTaskRow as Task
    from vera_shared.office.pm_presence import PULSE_TTL_S, SYNC_GRACE, detached, sync_due

    key = " ".join(label.casefold().split())
    await _lock_label(s, principal, key)
    now = utc_naive_now()
    since = now - timedelta(seconds=PULSE_TTL_S)
    i = RoomLeaseInstanceRow
    live = or_(i.last_seen_at > since,
               exists().where(Reg.executor_id == i.instance_id, Reg.epoch == i.epoch,
                              Reg.last_seen_at > since),
               exists().where(Task.holder_instance == i.instance_id, Task.lease_until > now))
    # Initial registration only needs Room. Consult the Office registry and leases
    # for colliding names, never for an unrelated or first-time enrollment.
    query = select(i.instance_id, i.label).where(i.principal == principal, i.instance_id != own,
                                                 i.label.is_not(None))
    if legacy:
        # Anonymous v1 workers may share a machine label when recovering a stale handle.
        # They must still not duplicate a named Room session.
        query = query.where(or_(i.client_info[SESSION_KEY].as_string().is_not(None),
                                i.client_info["executor_model"].as_string().is_not(None)))
    matches = [ident for ident, name in await s.execute(query) if " ".join(name.casefold().split()) == key]
    if matches:
        scheduled = (select(i, Reg.status, Reg.last_seen_at)
                     .outerjoin(Reg, (Reg.executor_id == i.instance_id) & (Reg.epoch == i.epoch)
                                & (Reg.principal == i.principal)).where(i.instance_id.in_(matches)))
        for row, status, registered_at in await s.execute(scheduled):
            if status in ("offline", "sleeping", "disabled", "archived"):
                continue
            info = row.client_info or {}
            seen = max(row.last_seen_at, registered_at) if registered_at else row.last_seen_at
            due = sync_due(info, row.epoch, seen)
            if due and now < due + SYNC_GRACE and not detached(info, row.epoch, seen, now):
                return True
    return bool(matches and await s.scalar(select(i.instance_id).where(i.instance_id.in_(matches), live).limit(1)))


async def _bind_session(s: AsyncSession, principal: str, session: str | None,
                        bound: str | None = None) -> str | None:
    if session is None:
        return bound
    key = session.casefold()
    if bound is not None:
        if bound.casefold() != key:
            raise ValueError("session label does not match this executor instance")
        return bound
    # A shared principal can have several instances. Serialize first binding
    # using the same case-insensitive label that the console uses to look up names.
    await _lock_session(s, principal, key)
    i = RoomLeaseInstanceRow
    q = select(i.instance_id, i.client_info).where(i.principal == principal,
                                                   i.client_info[SESSION_KEY].as_string().is_not(None))
    from vera_shared.room.name_takeover import free_silent

    for ident, info in (await s.execute(q)).all():
        if ((other := _stored_session(info)) is not None and other.casefold() == key
                and not await free_silent(s, ident, other)):
            raise RegistrationConflict("session label is already bound to another executor instance")
    return session
