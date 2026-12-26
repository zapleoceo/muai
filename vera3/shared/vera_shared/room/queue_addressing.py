"""Кому адресована карточка: имя сессии, самоподбор, назначение владельца, отправленный адресный запрос."""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import pm_owner_choice
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.task_fields import ASSIGNED


async def _own_label(s: AsyncSession, identity: LeaseIdentity | None,
                     session: str | None) -> str | None:
    """Имя сессии: из проверенной регистрации, а без неё из запроса."""
    registered = await s.get(RoomLeaseInstanceRow, identity.instance_id) if identity else None
    if registered is None:
        return session
    return (registered.client_info or {}).get("session") or registered.label or session


def _named_for(row: RoomTaskRow, label: str | None) -> bool:
    """Самоподбор: карточка с ответственным без автоподбора видна ему в его же очереди."""
    return bool(label and row.responsible == label and row.waiting_reason in (None, "", ASSIGNED)
                and is_self_pickup(row.project))


async def _addressed_elsewhere(s: AsyncSession, row: RoomTaskRow, now: Any,
                               identity: LeaseIdentity | None, *, named: bool) -> bool:
    if named:
        return False
    if await pm_owner_choice.owner_assigned(s, row):
        return True
    # при самоподборе адресный запрос никого не держит: карточку берёт первый подходящий
    return not is_self_pickup(row.project) and await _delivery_reserved(s, row, now, identity)


async def _delivery_reserved(s, row, now, identity) -> bool:
    if not row.responsible:
        return False
    body = ConsoleStudioItemRow.body
    reserved = await s.scalar(select(body).where(
        ConsoleStudioItemRow.kind == "inbox_delivery",
        body["room"].as_string() == row.room, body["task"].as_string() == row.task_id,
        body["state"].as_string() == "sent", body["target"].as_string() == row.responsible,
        body["deadline"].as_string() > now.isoformat(timespec="microseconds"),
    ).order_by(body["deadline"].as_string().desc()).limit(1))
    if not reserved:
        return False
    registered = await s.get(RoomLeaseInstanceRow, identity.instance_id) if identity else None
    if not registered or row.responsible not in ((registered.client_info or {}).get("session"), registered.principal):
        return True  # A request to a whole account is open to each of its sessions that suits the card.
    recipient = reserved.get("recipient")
    if not recipient:
        key = sha256(row.task_id.encode()).hexdigest()
        recipient = await s.scalar(select(RoomMessageRow.to_agent).where(
            RoomMessageRow.room == row.room, RoomMessageRow.task_id == row.task_id,
            RoomMessageRow.from_agent == "office_dashboard", RoomMessageRow.status == "request",
            RoomMessageRow.message_id == f"inbox-issue-{key}-{reserved.get('attempt', 0)}",
        ).limit(1))
    return registered.principal != recipient
