"""SQL access to Studio item bodies in the caller's session."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item


async def get_body(s: AsyncSession, kind: str, key: str, *, lock: bool) -> dict[str, Any] | None:
    query = select(Item.body).where(Item.kind == kind, Item.id == key)
    if lock:
        query = query.with_for_update()
    return (await s.execute(query)).scalar_one_or_none()
