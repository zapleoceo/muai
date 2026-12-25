"""Хранилище для `/event/{source}`, `/api/events/{id}` и сигналов присутствия.

Запись события идёт через общий писатель `vera_shared.ingest.writer` — тот же,
что у ингесторов, памяти и голоса: дедуп ON CONFLICT (UNIQUE
`uq_event_source_id`), чистка NUL, потолки длины и правило пустого текста.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.ingest.writer import write_event_once


async def insert_event_once(values: dict[str, Any]) -> tuple[int | None, bool]:
    """(id события, был ли это дедуп). При повторе — id уже существующей строки."""
    return await write_event_once(values)


async def get_event_row(event_id: int) -> EventRow | None:
    async with get_session() as s:
        return await s.get(EventRow, event_id)


async def store_connector_presence(connector: str, body: dict[str, Any]) -> None:
    """Одна строка присутствия коннектора: без переписки и без событий."""
    async with get_session() as s:
        stmt = pg_insert(ConsoleStudioItemRow).values(kind="connector", id=connector, body=body)
        await s.execute(stmt.on_conflict_do_update(index_elements=["kind", "id"], set_={"body": body}))


async def store_whatsapp_status(body: dict[str, Any]) -> None:
    """Один heartbeat привязки, без переписки и без новых событий памяти."""
    await store_connector_presence("whatsapp", body)
