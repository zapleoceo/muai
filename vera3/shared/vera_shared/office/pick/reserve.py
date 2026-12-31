"""Порог остатка лимита: меньше него новый разработчик не запускается. Один на всех исполнителей."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import studio_items
from vera_shared.db.engine import get_session

KIND, KEY = "developer_reserve", "all"


@dataclass(frozen=True)
class Reserve:
    #: начальное значение настройки, пока её не меняли (решение Дмитрия 01.01.2027)
    percent: float = 5.0
    version: int = 0


class ReserveChanged(RuntimeError):
    """Порог уже поменяли после того, как его прочитали."""


async def current(s: AsyncSession, *, lock: bool = False) -> Reserve:
    body = await studio_items.get_body(s, KIND, KEY, lock=lock)
    return Reserve(body["percent"], body["version"]) if body else Reserve()


async def save(percent: float, expected_version: int) -> Reserve:
    async with get_session() as s:
        if (await current(s, lock=True)).version != expected_version:
            raise ReserveChanged
        saved = Reserve(percent, expected_version + 1)
        await studio_items.upsert(s, KIND, KEY, {**vars(saved)})
        await s.commit()
    return saved
