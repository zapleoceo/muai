"""Идентичность экземпляра держателя аренды: principal × instance × epoch.

Сервер выдаёт instance при регистрации и непрозрачный handle `<instance_id>~<secret>`.
Резюм (reconnect) тем же principal повышает epoch и меняет секрет: старый handle больше
не резолвится, а аренды старой эпохи переходят к новой только через повторный claim
(rebind, с ростом fencing). clientInfo/label — подпись для людей, не доказательство.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from itertools import islice
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.task_errors import StaleLease
from vera_shared.timeutil import utc_naive_now

SEPARATOR = "~"
SESSION_KEY = "session"
MAX_CLIENT_INFO_KEYS = 20


class StaleInstance(StaleLease):
    """Handle неизвестен, принадлежит другому principal или вытеснен новой эпохой."""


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


async def _check_name(s, principal, label, own=None, *, legacy=False):
    if not label or not label.strip():
        return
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
            if due and now < due + SYNC_GRACE and not detached(info, row.epoch, seen):
                raise RegistrationConflict("executor name already bound to a live instance")
    if matches and await s.scalar(select(i.instance_id).where(i.instance_id.in_(matches), live).limit(1)):
        raise RegistrationConflict("executor name already bound to a live instance")


@dataclass(frozen=True)
class LeaseIdentity:
    instance_id: str
    epoch: int


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _split(handle: str) -> tuple[str, str]:
    instance_id, sep, secret = handle.partition(SEPARATOR)
    if not sep or not instance_id or not secret:
        raise StaleInstance("instance handle is malformed; call room_instance_hello")
    return instance_id, secret


async def _verified(s: Any, principal: str, handle: str, *,
                    for_update: bool) -> RoomLeaseInstanceRow:
    instance_id, secret = _split(handle)
    q = select(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.instance_id == instance_id)
    # FOR SHARE держит эпоху до конца транзакции операции: резюм ждёт её коммита
    q = q.with_for_update() if for_update else q.with_for_update(read=True)
    row = (await s.execute(q)).scalar_one_or_none()
    if (row is None or row.principal != principal
            or not hmac.compare_digest(row.secret_sha256, _digest(secret))):
        raise StaleInstance("instance handle is stale or not yours; call room_instance_hello "
                            "(pass resume=<your last handle> after a reconnect)")
    return row


async def verified_for_update(s: AsyncSession, principal: str, handle: str) -> RoomLeaseInstanceRow:
    return await _verified(s, principal, handle, for_update=True)


async def resolve_instance(s: Any, principal: str,
                           handle: str | None) -> LeaseIdentity | None:
    """None — старый клиент без instance (режим legacy)."""
    if handle is None:
        return None
    row = await _verified(s, principal, handle, for_update=False)
    return LeaseIdentity(row.instance_id, row.epoch)


async def instance_profile(principal: str, handle: str, *, acknowledgement: tuple[int, str] | None = None) -> dict:
    """Check handle, principal and epoch before reading or acknowledging the current profile."""
    async with get_session() as s:
        row = await _verified(s, principal, handle, for_update=acknowledgement is not None)
        info = dict(row.client_info or {})
        if acknowledgement is not None:
            if not info.get("executor_model"):
                raise ValueError("room_executor_register required")
            version, digest = acknowledgement
            info.update(rules_version=version, rules_digest=digest, rules_epoch=row.epoch)
            row.client_info = info
            await s.flush()
        epoch = row.epoch
        if acknowledgement is not None:
            await s.commit()
        return {**info, "epoch": epoch}


def _clean_info(client_info: dict[str, Any] | None) -> dict[str, Any]:
    items = ((str(key)[:64], value) for key, value in (client_info or {}).items()
             if str(key) not in (SESSION_KEY, "_passport_poll", "_pm_presence", "_office_listener"))
    return {key: str(value)[:200] for key, value in islice(items, MAX_CLIENT_INFO_KEYS)}


def _stored_session(info: dict[str, Any]) -> str | None:
    session = info.get(SESSION_KEY)
    return session if isinstance(session, str) and session else None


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
    q = select(i.client_info).where(i.principal == principal,
                                    i.client_info[SESSION_KEY].as_string().is_not(None))
    for info in (await s.execute(q)).scalars():
        if (other := _stored_session(info)) is not None and other.casefold() == key:
            raise RegistrationConflict("session label is already bound to another executor instance")
    return session


async def register_instance(*, principal: str, label: str | None = None,
                            client_info: dict[str, Any] | None = None,
                            resume: str | None = None,
                            check_display_name: bool = False,
                            session: str | None = None) -> dict[str, Any]:
    """label — имя, которое владелец дал исполнителю; пульт показывает его вместо составного."""
    secret = secrets.token_urlsafe(24)
    now = utc_naive_now()
    async with get_session() as s:
        if resume is not None:
            row = await _verified(s, principal, resume, for_update=True)
            bound = await _bind_session(s, principal, session, _stored_session(row.client_info))
            if label and label != row.label:
                await _check_name(s, principal, label, row.instance_id)
            info = _clean_info(client_info) if client_info is not None else row.client_info
            row.client_info = {**info, SESSION_KEY: bound} if bound else info
            row.epoch += 1
            row.secret_sha256, row.last_seen_at = _digest(secret), now
            if label is not None:
                row.label = label
        else:
            bound = await _bind_session(s, principal, session)
            named = bool(session or (client_info or {}).get("executor_model"))
            if check_display_name or named:
                await _check_name(s, principal, label, legacy=not named)
            info = _clean_info(client_info)
            if bound is not None:
                info[SESSION_KEY] = bound
            row = RoomLeaseInstanceRow(
                instance_id=f"li_{secrets.token_hex(8)}", principal=principal, epoch=1,
                secret_sha256=_digest(secret), label=label,
                client_info=info, created_at=now, last_seen_at=now)
            s.add(row)
        issued = {"instance_id": row.instance_id, "epoch": row.epoch, "principal": principal,
                  "label": row.label, "resumed": resume is not None,
                  "instance": f"{row.instance_id}{SEPARATOR}{secret}"}
        await s.commit()
    return issued


async def name_instance(s: AsyncSession, principal: str, handle: str, name: str | None,
                        session: str | None) -> LeaseIdentity:
    """Update the verified instance in the caller's enrollment transaction."""
    row = await _verified(s, principal, handle, for_update=True)
    previous = _stored_session(row.client_info)
    bound = await _bind_session(s, principal, session, previous)
    if name is not None:
        if name != row.label:
            await _check_name(s, principal, name, row.instance_id)
        row.label = name
    if bound != previous:
        row.client_info = {**row.client_info, SESSION_KEY: bound}
    row.last_seen_at = utc_naive_now()
    return LeaseIdentity(row.instance_id, row.epoch)
