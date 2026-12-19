"""SQL настроек пульта (`console_prefs`, миграция 100)."""
from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsolePrefRow
from vera_shared.timeutil import utc_naive_now


async def all_prefs(s: AsyncSession) -> dict[str, Any]:
    return {row.key: row.value for row in (await s.execute(select(ConsolePrefRow))).scalars()}


async def get_pref(s: AsyncSession, key: str) -> Any:
    row = await s.get(ConsolePrefRow, key)
    return None if row is None else row.value


async def put_pref(s: AsyncSession, key: str, value: Any) -> None:
    """Повтор того же значения ничего не пишет: иначе триггер будил бы все устройства зря."""
    row = await s.get(ConsolePrefRow, key)
    if row is None:
        s.add(ConsolePrefRow(key=key, value=value, updated_at=utc_naive_now()))
    elif row.value != value:
        row.value, row.updated_at = value, utc_naive_now()


async def delete_pref(s: AsyncSession, key: str) -> None:
    await s.execute(delete(ConsolePrefRow).where(ConsolePrefRow.key == key))
