"""Чтение и запись прав клиентов хаба: строка клиента заблокирована, пока право меняется."""
from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub.access_log import note_access
from vera_shared.hub.names import access_level

from dashboard.console.vera.hub_access_rules import access_via
from dashboard.console.vera.hub_catalog import visible_in_personal_hub
from dashboard.console.vera.room_access_guard import lock_registration

Inventory = dict[str, HubUpstreamRow]


class StaleAccess(Exception):
    """Экран видел другую версию прав или списка коннекторов."""


async def _inventory(session: AsyncSession, *, lock: bool = False) -> Inventory:
    query = select(HubUpstreamRow).order_by(HubUpstreamRow.id)
    if lock:
        query = query.with_for_update(read=True)
    return {f"{row.project}/{row.slug}": row for row in await session.scalars(query)}


def shown(inventory: Inventory) -> Inventory:
    return {key: row for key, row in inventory.items() if visible_in_personal_hub(row.project, row.slug)}


def client_view(row: HubAgentRow, inventory: Inventory) -> dict[str, Any]:
    allow = list(row.allow or [])
    # Поколения строк входят в отметку: замена сервера под тем же именем тоже делает экран устаревшим.
    stamp = [row.id, sorted(allow), row.enabled, row.access_generation,
             [[key, up.id, up.access_generation] for key, up in inventory.items()]]
    rev = int.from_bytes(sha256(json.dumps(stamp).encode()).digest()[:6], "big")
    access = {key: {"level": access_level(allow, key, actor=row.name), "via": access_via(allow, key)}
              for key in shown(inventory)}
    return {"id": row.id, "name": row.name, "token_prefix": row.token_prefix, "enabled": row.enabled,
            "rev": rev, "access": access, "last_seen_at": row.last_seen_at}


async def read_access() -> tuple[list[dict[str, Any]], Inventory]:
    async with get_session() as session:
        inventory = await _inventory(session)
        rows = await session.scalars(select(HubAgentRow).order_by(HubAgentRow.name))
        return [client_view(row, inventory) for row in rows], shown(inventory)


async def _locked(session: AsyncSession, client_id: int) -> HubAgentRow:
    row = await session.scalar(select(HubAgentRow).where(HubAgentRow.id == client_id).with_for_update())
    if row is None:
        raise LookupError(f"hub client {client_id} not found")
    return row


async def edit_access(client_id: int, expected_rev: int,
                      change: Callable[[list[str], Inventory], list[str]], *,
                      room_ref: str | None = None) -> dict[str, Any]:
    """`change` получает нынешние права и все строки хаба, возвращает новые права."""
    async with get_session() as session:
        if room_ref is not None and not await lock_registration(session, room_ref, client_id):
            raise StaleAccess
        row = await _locked(session, client_id)
        inventory = await _inventory(session, lock=True)
        before = client_view(row, inventory)
        if before["rev"] != expected_rev:
            raise StaleAccess
        allow = change(list(row.allow or []), inventory)
        if set(allow) == set(row.allow or []):
            return before
        await note_access(session, f"client:{row.id}", row.name, row.allow or [], allow)
        row.allow = allow
        await session.flush()
        # Поколение прав меняет триггер БД: без повторного чтения отметка сразу была бы устаревшей.
        await session.refresh(row)
        view = client_view(row, inventory)
        await session.commit()
        return view
