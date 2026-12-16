"""Секреты пульта в БД: зашифрованные значения и поколение намерения (compare-and-set)."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.timeutil import utc_naive_now


async def read(name: str) -> tuple[str, datetime] | None:
    async with get_session() as s:
        row = await s.get(ConsoleSecretRow, name)
        if row is None or row.value_enc is None or row.verified_at is None:
            return None
        return row.value_enc, row.verified_at


async def generation(name: str) -> int:
    async with get_session() as s:
        found = (await s.execute(select(ConsoleSecretRow.generation)
                                 .where(ConsoleSecretRow.name == name))).scalar_one_or_none()
        return found or 0


async def secret_snapshot(name: str) -> tuple[int, str | None, datetime | None]:
    """Возвращает значение и его версию одним чтением, в том числе после отзыва."""
    async with get_session() as s:
        row = await s.get(ConsoleSecretRow, name)
        return (row.generation, row.value_enc, row.verified_at) if row else (0, None, None)


async def clear_if(name: str, expected: int) -> bool:
    """Подтверждение в старой вкладке не должно удалить новую привязку."""
    return await _swap(name, expected, None, None)


async def _swap(name: str, expected: int | None, value_enc: str | None,
                verified_at: datetime | None) -> bool:
    """Новое поколение при совпадении ожидаемого; expected=None — безусловно (отключение)."""
    now = utc_naive_now()
    async with get_session() as s:
        q = update(ConsoleSecretRow).where(ConsoleSecretRow.name == name)
        if expected is not None:
            q = q.where(ConsoleSecretRow.generation == expected)
        result = await s.execute(q.values(
            value_enc=value_enc, verified_at=verified_at, updated_at=now,
            generation=ConsoleSecretRow.generation + 1))
        if result.rowcount:
            await s.commit()
            return True
        if expected not in (None, 0):
            return False
        s.add(ConsoleSecretRow(name=name, value_enc=value_enc, verified_at=verified_at,
                               generation=1, updated_at=now))
        try:
            await s.commit()
        except IntegrityError:
            await s.rollback()
            return False
        return True


async def write_if(name: str, value_enc: str, verified_at: datetime, expected: int) -> bool:
    return await _swap(name, expected, value_enc, verified_at)


async def clear(name: str) -> bool:
    """Отключение: пустое значение и новое поколение — проверка, начатая раньше, уже не запишет."""
    had = await read(name) is not None
    # первая строка могла появиться между UPDATE и INSERT — тогда второй проход её обновит
    if not await _swap(name, None, None, None):
        await _swap(name, None, None, None)
    return had
