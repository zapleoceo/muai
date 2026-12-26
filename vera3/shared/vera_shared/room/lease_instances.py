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

from sqlalchemy import ColumnElement, and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.agent_names import stated_model
from vera_shared.office.name_book import remember_name
from vera_shared.room.personal import PERMANENT_NAMES
from vera_shared.room.task_errors import StaleLease
from vera_shared.timeutil import utc_naive_now

SEPARATOR = "~"
SESSION_KEY = "session"
#: Server-only binding of a revocable recovery key to the session: {"sha256", "bound_at", "epoch"}.
RECOVERY_KEY = "_recovery"
#: Audit kind of the owner's release of a name (console session_release).
NAME_FREED = "session_freed"
MAX_CLIENT_INFO_KEYS = 20
RECOVERY_AUDIT = "session_recovered"
#: One item per withdrawn key, id = its sha256. Such a key is never bound or accepted again, for any session.
REVOKED_KEY = "recovery_key_revoked"
#: The public id of the OAuth client whose token made the last entry. A record for the owner, it proves no session.
OAUTH_CLIENT_KEY = "_oauth_client"
_SERVER_KEYS = (SESSION_KEY, RECOVERY_KEY, "_passport_poll", "_pm_presence", "_office_listener",
                "_broker_account", "_signal", OAUTH_CLIENT_KEY)
_HEX = frozenset("0123456789abcdef")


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


async def _is_forgotten(s: AsyncSession, handle: str) -> bool:
    """The registration was removed after a long silence. A live row with another secret is not that."""
    return await s.get(RoomLeaseInstanceRow, _split(handle)[0]) is None


async def forgotten(handle: str) -> bool:
    async with get_session() as s:
        return await _is_forgotten(s, handle)


def handle_owner(principal: str, handle: str) -> ColumnElement[bool]:
    """The row that this live handle opens, as a condition for an UPDATE."""
    instance_id, secret = _split(handle)
    i = RoomLeaseInstanceRow
    return and_(i.instance_id == instance_id, i.principal == principal, i.secret_sha256 == _digest(secret))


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
             if str(key) not in _SERVER_KEYS)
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


async def _recover(s: AsyncSession, *, principal: str, session: str | None, recovery: str,
                   label: str | None, client_info: dict[str, Any] | None, rotate: str | None,
                   secret: str, now: Any) -> RoomLeaseInstanceRow | None:
    """The registered client proves its own session with its recovery key, not with principal or label.

    One transaction: the session lock, the only instance bound to the session, the key, the absence of
    a foreign live lease and of an owner's ban, then an epoch step guarded by the old epoch. The old handle
    dies; leases of this instance stay and pass to the new epoch only by a claim (rebind, fencing +1).
    None: nobody holds the session, its registration was removed. The key opens nothing then."""
    from sqlalchemy import update

    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg

    if not session:
        raise RegistrationConflict("recovery needs the session label it was bound to")
    if not 32 <= len(recovery) <= 200:
        raise RegistrationConflict("recovery key does not match this session")
    key = session.casefold()
    i = RoomLeaseInstanceRow
    q = select(i.instance_id, i.client_info).where(i.principal == principal,
                                                   i.client_info[SESSION_KEY].as_string().is_not(None))
    owners = [ident for ident, info in await s.execute(q)
              if (bound := _stored_session(info)) is not None and bound.casefold() == key]
    if not owners:
        # A name with rights is never removed, so a key for a free one is wrong.
        if key in PERMANENT_NAMES or await _not_revoked(s, _digest(recovery)) is None:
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
    if (bound is None or bound.casefold() != key or not isinstance(stored, dict)
            or not isinstance(stored.get("sha256"), str)
            or not hmac.compare_digest(stored["sha256"], _digest(recovery))
            or await _not_revoked(s, stored["sha256"]) is None):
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
    info = {**info, SESSION_KEY: bound, RECOVERY_KEY: binding}
    changed = await s.execute(update(i).where(i.instance_id == row.instance_id, i.epoch == epoch).values(
        epoch=epoch + 1, secret_sha256=_digest(secret), last_seen_at=now, client_info=info,
        label=label if label is not None else row.label).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        raise RegistrationConflict("the session changed meanwhile; try again")
    if reg is not None:
        reg.ready_until = None  # The readiness of the old epoch does not carry over.
    s.add(Item(kind=RECOVERY_AUDIT, id=f"{row.instance_id}:{epoch}", body={
        "at": now.isoformat(), "by": "self", "principal": principal, "instance_id": row.instance_id,
        "epoch": epoch, "new_epoch": epoch + 1, "session": bound, "rotated": bool(rotate)}))
    await s.flush()
    return await s.scalar(select(i).where(i.instance_id == row.instance_id)
                          .execution_options(populate_existing=True))


async def register_instance(*, principal: str, label: str | None = None,
                            client_info: dict[str, Any] | None = None,
                            resume: str | None = None,
                            check_display_name: bool = False,
                            session: str | None = None,
                            recovery: str | None = None,
                            recovery_sha256: str | None = None,
                            issue_recovery: bool = False,
                            oauth_client: str | None = None) -> dict[str, Any]:
    """label — чем занят исполнитель, словами. Как его показать, решает `agent_names.agent_name`.

    recovery_sha256 binds (or, with a live handle, rotates) the session's recovery key.
    recovery — the key itself, used only when the handle is lost: returns the same instance with a new epoch.
    A withdrawn key is not bound again.
    issue_recovery — make a key for a named session that has none and brought no usable digest.
    The answer carries it once as recovery_key; only its sha256 is stored.
    A handle or a key of a removed registration gives nothing old: the caller gets a new instance at once."""
    rotate = recovery_digest(recovery_sha256)
    fresh_key = None
    secret = secrets.token_urlsafe(24)
    now = utc_naive_now()
    async with get_session() as s:
        row, recovered = None, False
        if resume is not None:
            try:
                row = await _verified(s, principal, resume, for_update=True)
            except StaleInstance:
                if not await _is_forgotten(s, resume):
                    raise
                resume = None
        elif recovery is not None:
            row = await _recover(s, principal=principal, session=session, recovery=recovery, label=label,
                                 client_info=client_info, rotate=rotate, secret=secret, now=now)
            recovered = row is not None
            issue_recovery = issue_recovery or not recovered
        if row is not None and not recovered:
            now = utc_naive_now()  # After the lock: later than any contact written while we waited.
            bound = await _bind_session(s, principal, session, _stored_session(row.client_info))
            if label != row.label:
                label = await _own_label(s, principal, label, bound, row.instance_id)
            info = _clean_info(client_info) if client_info is not None else row.client_info
            if "executor_model" in info:  # the same session: `unknown` does not erase the model it has named
                info = {**info, "executor_model": stated_model(
                    info["executor_model"], (row.client_info or {}).get("executor_model"))}
            kept = _kept_recovery(row.client_info)
            info = {**info, **kept}
            info.pop("_signal", None)  # The mark belongs to the replaced handle.
            rotate = await _not_revoked(s, rotate)
            if issue_recovery and bound and not rotate and not kept:
                fresh_key = secrets.token_urlsafe(32)
            if bound and (digest := _digest(fresh_key) if fresh_key else rotate):
                info[RECOVERY_KEY] = _recovery_binding(digest, row.epoch + 1, now)
            row.client_info = {**info, SESSION_KEY: bound} if bound else info
            row.epoch += 1
            row.secret_sha256, row.last_seen_at = _digest(secret), now
            if label is not None:
                row.label = label
        elif row is None:
            bound = await _bind_session(s, principal, session)
            named = bool(session or (client_info or {}).get("executor_model"))
            if check_display_name or named:
                label = await _own_label(s, principal, label, bound, legacy=not named)
            info = _clean_info(client_info)
            if bound is not None:
                info[SESSION_KEY] = bound
                rotate = await _not_revoked(s, rotate)
                if issue_recovery and not rotate:
                    fresh_key = secrets.token_urlsafe(32)
                if digest := _digest(fresh_key) if fresh_key else rotate:
                    info[RECOVERY_KEY] = _recovery_binding(digest, 1, now)
            row = RoomLeaseInstanceRow(
                instance_id=f"li_{secrets.token_hex(8)}", principal=principal, epoch=1,
                secret_sha256=_digest(secret), label=label,
                client_info=info, created_at=now, last_seen_at=now)
            s.add(row)
        info = {k: v for k, v in (row.client_info or {}).items() if k != OAUTH_CLIENT_KEY}
        row.client_info = {**info, OAUTH_CLIENT_KEY: oauth_client} if oauth_client else info
        await remember_name(s, principal, _stored_session(row.client_info), label=row.label)
        issued = {"instance_id": row.instance_id, "epoch": row.epoch, "principal": principal,
                  "label": row.label, "resumed": resume is not None or recovered,
                  "recovered": recovered,
                  "recovery_bound": bool((row.client_info or {}).get(RECOVERY_KEY)),
                  "instance": f"{row.instance_id}{SEPARATOR}{secret}",
                  **({"recovery_key": fresh_key} if fresh_key else {})}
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
            name = await _own_label(s, principal, name, bound, row.instance_id) or row.label
        row.label = name
    await remember_name(s, principal, bound, label=row.label)
    if bound != previous:
        row.client_info = {**row.client_info, SESSION_KEY: bound}
    row.last_seen_at = utc_naive_now()
    return LeaseIdentity(row.instance_id, row.epoch)
