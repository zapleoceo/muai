"""SQL access to Studio item bodies."""
from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item


async def get_body(s: AsyncSession, kind: str, key: str, *, lock: bool) -> dict[str, Any] | None:
    query = select(Item.body).where(Item.kind == kind, Item.id == key)
    if lock:
        query = query.with_for_update()
    return (await s.execute(query)).scalar_one_or_none()


async def upsert(s: AsyncSession, kind: str, key: str, body: dict[str, Any]) -> None:
    insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
    statement = insert(Item).values(kind=kind, id=key, body=body)
    await s.execute(statement.on_conflict_do_update(
        index_elements=["kind", "id"], set_={"body": statement.excluded.body}))


async def find(kind: str, key: str, *, session: AsyncSession | None = None,
               lock: bool = False) -> dict[str, Any] | None:
    async with (get_session() if session is None else nullcontext(session)) as db:
        body = await get_body(db, kind, key, lock=lock)
    return dict(body) if body else None


async def put(kind: str, key: str, body: dict[str, Any], *,
              session: AsyncSession | None = None) -> dict[str, Any]:
    data = {**body, "id": key}
    async with (get_session() if session is None else nullcontext(session)) as db:
        await upsert(db, kind, key, data)
    return data
