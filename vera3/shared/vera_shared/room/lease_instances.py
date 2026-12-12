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
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.task_errors import StaleLease
from vera_shared.timeutil import utc_naive_now

SEPARATOR = "~"
MAX_CLIENT_INFO_KEYS = 20


class StaleInstance(StaleLease):
    """Handle неизвестен, принадлежит другому principal или вытеснен новой эпохой."""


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


async def resolve_instance(s: Any, principal: str,
                           handle: str | None) -> LeaseIdentity | None:
    """None — старый клиент без instance (режим legacy)."""
    if handle is None:
        return None
    row = await _verified(s, principal, handle, for_update=False)
    return LeaseIdentity(row.instance_id, row.epoch)


def _clean_info(client_info: dict[str, Any] | None) -> dict[str, Any]:
    info = dict(list((client_info or {}).items())[:MAX_CLIENT_INFO_KEYS])
    return {str(k)[:64]: str(v)[:200] for k, v in info.items()}


async def register_instance(*, principal: str, label: str | None = None,
                            client_info: dict[str, Any] | None = None,
                            resume: str | None = None) -> dict[str, Any]:
    secret = secrets.token_urlsafe(24)
    now = utc_naive_now()
    async with get_session() as s:
        if resume is not None:
            row = await _verified(s, principal, resume, for_update=True)
            row.epoch += 1
            row.secret_sha256, row.last_seen_at = _digest(secret), now
            if label is not None:
                row.label = label
        else:
            row = RoomLeaseInstanceRow(
                instance_id=f"li_{secrets.token_hex(8)}", principal=principal, epoch=1,
                secret_sha256=_digest(secret), label=label,
                client_info=_clean_info(client_info), created_at=now, last_seen_at=now)
            s.add(row)
        issued = {"instance_id": row.instance_id, "epoch": row.epoch, "principal": principal,
                  "label": row.label, "resumed": resume is not None,
                  "instance": f"{row.instance_id}{SEPARATOR}{secret}"}
        await s.commit()
    return issued
