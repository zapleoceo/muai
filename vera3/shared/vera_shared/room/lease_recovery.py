"""Ключ восстановления сессии: привязка, отзыв и вход по ключу, когда handle потерян.

Сервер хранит только sha256 ключа. Отозванный ключ не привязывается и не принимается снова.
"""
from __future__ import annotations

import hmac
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.lease_check import _digest
from vera_shared.room.lease_keys import (
    _SERVER_KEYS,
    RECOVERY_KEY,
    SESSION_KEY,
    _clean_info,
    _stored_session,
)
from vera_shared.room.lease_names import RegistrationConflict, _lock_session
from vera_shared.room.personal import rights_names
from vera_shared.timeutil import utc_naive_now

RECOVERY_AUDIT = "session_recovered"
#: One item per withdrawn key, id = its sha256. Such a key is never bound or accepted again, for any session.
REVOKED_KEY = "recovery_key_revoked"
_HEX = frozenset("0123456789abcdef")


def recovery_digest(value: str | None) -> str | None:
    """A client-made key digest: 64 lower-case hex. The key itself never reaches the server at binding."""
    if value is None:
        return None
    if len(value) != 64 or not set(value) <= _HEX:
        raise ValueError("recovery_sha256 must be 64 lower-case hex characters (sha256 of your recovery key)")
    return value


def _recovery_binding(digest: str, epoch: int, now: Any) -> dict[str, Any]:
    return {"sha256": digest, "bound_at": now.isoformat(), "epoch": epoch}


def _kept_recovery(info: dict[str, Any] | None) -> dict[str, Any]:
    stored = (info or {}).get(RECOVERY_KEY)
    return {RECOVERY_KEY: stored} if isinstance(stored, dict) and stored.get("sha256") else {}


async def revoke_key(s: AsyncSession, info: dict[str, Any]) -> bool:
    """Take the key off client_info and remember it as withdrawn. The caller holds the instance row."""
    from vera_shared.db.models_console import ConsoleStudioItemRow as Item

    stored = _kept_recovery({RECOVERY_KEY: info.pop(RECOVERY_KEY, None)})
    if not stored:
        return False
    await s.merge(Item(kind=REVOKED_KEY, id=stored[RECOVERY_KEY]["sha256"],
                       body={"at": utc_naive_now().isoformat()}))
    return True


async def _not_revoked(s: AsyncSession, digest: str | None) -> str | None:
    from vera_shared.db.models_console import ConsoleStudioItemRow as Item

    return digest if digest and await s.get(Item, (REVOKED_KEY, digest)) is None else None


async def _foreign_leases(s: AsyncSession, principal: str, own: str, session: str, now: Any) -> list[Any]:
    """Live leases taken under this session name by anyone but the recovering instance."""
    from vera_shared.db.models_room import RoomTaskRow as Task

    held = await s.scalars(select(Task).where(Task.lease_holder == principal, Task.lease_until > now))
    key = session.casefold()
    return [task for task in held if task.holder_instance != own
            and (task.holder_session or "").casefold() == key]


async def _key_fits(s: AsyncSession, stored: Any, recovery: str) -> bool:
    return (isinstance(stored, dict) and isinstance(stored.get("sha256"), str)
            and hmac.compare_digest(stored["sha256"], _digest(recovery))
            and await _not_revoked(s, stored["sha256"]) is not None)


async def _recover(s: AsyncSession, *, principal: str, session: str | None, recovery: str | None,
                   label: str | None, client_info: dict[str, Any] | None, rotate: str | None,
                   secret: str, now: Any, attested: bool = False) -> RoomLeaseInstanceRow | None:
    """The registered client proves its own session with its recovery key, not with principal or label.

    One transaction: the session lock, the only instance bound to the session, the key, the absence of
    a foreign live lease and of an owner's ban, then an epoch step guarded by the old epoch. The old handle
    dies; leases of this instance stay and pass to the new epoch only by a claim (rebind, fencing +1).
    None: nobody holds the session, its registration was removed. The key opens nothing then.

    attested: the server itself has proved the caller as the keeper of this session (the dedicated login
    of the hub the owner approved), so no key is asked. Every other check stays."""
    from sqlalchemy import update

    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg

    recovery = recovery or ""
    if not session:
        raise RegistrationConflict("recovery needs the session label it was bound to")
    if not attested and not 32 <= len(recovery) <= 200:
        raise RegistrationConflict("recovery key does not match this session")
    key = session.casefold()
    i = RoomLeaseInstanceRow
    q = select(i.instance_id, i.client_info).where(i.principal == principal,
                                                   i.client_info[SESSION_KEY].as_string().is_not(None))
    owners = [ident for ident, info in await s.execute(q)
              if (bound := _stored_session(info)) is not None and bound.casefold() == key]
    if not owners:
        if attested:  # The name is free: the keeper binds it by an ordinary registration.
            return None
        # A name with rights is never removed, so a key for a free one is wrong.
        if key in rights_names() or await _not_revoked(s, _digest(recovery)) is None:
            raise RegistrationConflict("recovery key does not match this session")
        return None
    if len(owners) != 1:
        raise RegistrationConflict("session label is ambiguous; ask the owner")
    # The row first, then the names: the same order as a resume and as the owner's release.
    row = await s.scalar(select(i).where(i.instance_id == owners[0]).with_for_update()
                         .execution_options(populate_existing=True))
    await _lock_session(s, principal, key)
    if row is None:  # Removed while we waited for it.
        return None
    await s.refresh(row)  # The name may have been freed while we waited for the lock.
    bound = _stored_session(row.client_info)
    stored = (row.client_info or {}).get(RECOVERY_KEY)
    if (bound is None or bound.casefold() != key
            or not (attested or await _key_fits(s, stored, recovery))):
        raise RegistrationConflict("recovery key does not match this session")
    reg = await s.get(Reg, row.instance_id, with_for_update=True)
    if reg is not None and reg.status == "disabled":
        raise RegistrationConflict("this executor is disabled by the owner")
    if await _foreign_leases(s, principal, row.instance_id, bound, now):
        raise RegistrationConflict("another holder has a live lease under this session; wait for its end")
    epoch = row.epoch
    rotate = await _not_revoked(s, rotate)
    info = _clean_info(client_info) if client_info is not None else {
        k: v for k, v in (row.client_info or {}).items() if k not in _SERVER_KEYS}
    binding = _recovery_binding(rotate, epoch + 1, now) if rotate else stored
    info = {**info, SESSION_KEY: bound}
    if isinstance(binding, dict) and binding.get("sha256"):  # An attested return may have no key at all.
        info[RECOVERY_KEY] = binding
    changed = await s.execute(update(i).where(i.instance_id == row.instance_id, i.epoch == epoch).values(
        epoch=epoch + 1, secret_sha256=_digest(secret), last_seen_at=now, client_info=info,
        label=label if label is not None else row.label).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        raise RegistrationConflict("the session changed meanwhile; try again")
    if reg is not None:
        reg.ready_until = None  # The readiness of the old epoch does not carry over.
    s.add(Item(kind=RECOVERY_AUDIT, id=f"{row.instance_id}:{epoch}", body={
        "at": now.isoformat(), "by": "hub" if attested else "self", "principal": principal,
        "instance_id": row.instance_id, "epoch": epoch, "new_epoch": epoch + 1, "session": bound, "rotated": bool(rotate)}))
    await s.flush()
    return await s.scalar(select(i).where(i.instance_id == row.instance_id)
                          .execution_options(populate_existing=True))
