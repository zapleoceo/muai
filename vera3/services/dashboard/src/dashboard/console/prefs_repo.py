"""SQL настроек пульта (`console_prefs`, миграция 100)."""
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsolePrefRow
from vera_shared.timeutil import utc_naive_now


async def all_prefs(s: AsyncSession) -> dict[str, Any]:
    return {row.key: row.value for row in (await s.execute(select(ConsolePrefRow))).scalars()}


MAX_ATTEMPTS = 5


async def _snapshot(s: AsyncSession, key: str) -> tuple[Any, Any]:
    """Значение и метка версии строки; столбцы, а не объект: каждый раз читается свежее."""
    row = (await s.execute(select(ConsolePrefRow.value, ConsolePrefRow.updated_at)
                           .where(ConsolePrefRow.key == key))).first()
    return (None, None) if row is None else (row[0], row[1])


async def update_pref(s: AsyncSession, key: str, decide: Callable[[Any], Any]) -> bool:
    """Условная запись (compare-and-set): `decide(сохранённое)` даёт новое значение или None.

    Обновление выполняется только если строка всё ещё той версии, по которой принято решение
    (`updated_at`). Параллельная запись из другой вкладки меняет версию: обновление не проходит,
    решение принимается заново по свежей строке. Так «прочитал, сравнил, записал» не затирает
    чужую более позднюю правку. False — писать нечего или после повторов не вышло.
    """
    for _ in range(MAX_ATTEMPTS):
        stored, version = await _snapshot(s, key)
        value = decide(stored)
        if value is None:
            return True
        now = utc_naive_now()
        if version is None:
            s.add(ConsolePrefRow(key=key, value=value, updated_at=now))
            try:
                await s.commit()
            except IntegrityError:  # другая вкладка успела вставить первой
                await s.rollback()
                continue
            return True
        # метка обязана вырасти, иначе два подряд обновления в одну микросекунду неразличимы
        fresh = max(now, version + timedelta(microseconds=1))
        done = await s.execute(update(ConsolePrefRow).where(
            ConsolePrefRow.key == key, ConsolePrefRow.updated_at == version,
        ).values(value=value, updated_at=fresh))
        await s.commit()
        if done.rowcount:
            return True
    return False


async def put_pref(s: AsyncSession, key: str, value: Any) -> None:
    """Повтор того же значения ничего не пишет: иначе триггер будил бы все устройства зря."""
    row = await s.get(ConsolePrefRow, key)
    if row is None:
        s.add(ConsolePrefRow(key=key, value=value, updated_at=utc_naive_now()))
    elif row.value != value:
        row.value, row.updated_at = value, utc_naive_now()


async def delete_pref(s: AsyncSession, key: str) -> None:
    await s.execute(delete(ConsolePrefRow).where(ConsolePrefRow.key == key))
