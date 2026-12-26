"""Проверка экземпляра по handle `<instance_id>~<secret>`: principal, секрет и текущая эпоха.

В БД хранится только sha256 секрета, сравнение — `hmac.compare_digest`.
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.task_errors import StaleLease

SEPARATOR = "~"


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
