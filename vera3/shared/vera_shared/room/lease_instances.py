"""Идентичность экземпляра держателя аренды: principal × instance × epoch.

Сервер выдаёт instance при регистрации и непрозрачный handle `<instance_id>~<secret>`.
Резюм (reconnect) тем же principal повышает epoch и меняет секрет: старый handle больше
не резолвится, а аренды старой эпохи переходят к новой только через повторный claim
(rebind, с ростом fencing). clientInfo/label — подпись для людей, не доказательство.

Здесь регистрация и смена имени. Проверка handle — lease_check, имена и блокировки — lease_names,
ключ восстановления — lease_recovery, служебные ключи client_info — lease_keys.
"""
from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.agent_names import stated_model
from vera_shared.office.machine_leads import expire_before_contact
from vera_shared.office.name_book import remember_name
from vera_shared.room.lease_check import (
    SEPARATOR,
    LeaseIdentity,
    StaleInstance,
    _digest,
    _is_forgotten,
    _verified,
)
from vera_shared.room.lease_keys import (
    DUTY_KEY,
    OAUTH_CLIENT_KEY,
    RECOVERY_KEY,
    SESSION_KEY,
    _clean_info,
    _stored_session,
)
from vera_shared.room.lease_names import _bind_session, _own_label
from vera_shared.room.lease_recovery import (
    _kept_recovery,
    _not_revoked,
    _recover,
    _recovery_binding,
    recovery_digest,
)
from vera_shared.timeutil import utc_naive_now


async def register_instance(*, principal: str, label: str | None = None,
                            client_info: dict[str, Any] | None = None,
                            resume: str | None = None,
                            check_display_name: bool = False,
                            session: str | None = None,
                            recovery: str | None = None,
                            recovery_sha256: str | None = None,
                            issue_recovery: bool = False,
                            oauth_client: str | None = None,
                            attested: bool = False) -> dict[str, Any]:
    """label — чем занят исполнитель, словами. Как его показать, решает `agent_names.agent_name`.

    attested — the server has proved the caller as the keeper of this session by its dedicated hub login:
    without a handle and a key the same instance returns with a new epoch. A caller never sets it.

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
        elif recovery is not None or attested:
            row = await _recover(s, principal=principal, session=session, recovery=recovery, label=label,
                                 client_info=client_info, rotate=rotate, secret=secret, now=now,
                                 attested=attested and recovery is None)
            recovered = row is not None
            issue_recovery = issue_recovery or (recovery is not None and not recovered)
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
            info.pop(DUTY_KEY, None)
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
    now = utc_naive_now()
    await expire_before_contact(s, row, now)
    row.last_seen_at = now
    return LeaseIdentity(row.instance_id, row.epoch)
