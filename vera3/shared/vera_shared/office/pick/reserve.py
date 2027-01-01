"""Порог остатка лимита: меньше него новый разработчик не запускается. Один на всех исполнителей."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import studio_items
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.pick.rank import limits_exhausted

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


def below(reg: OfficeExecutorRow | None, now: datetime, percent: float) -> bool:
    """Остаток сессии не даёт выдать ей новую работу. Без замеров остаток не считается малым.
    now — UTC, с поясом или без."""
    if reg is None:
        return False
    at = now if now.tzinfo else now.replace(tzinfo=UTC)
    return limits_exhausted(reg.quota_state, reg.limits or (), at, percent)


async def short(s: AsyncSession, instance_id: str | None, now: datetime) -> bool:
    """Та же проверка по экземпляру, с действующим порогом. Для всех путей автоматической выдачи."""
    reg = await s.get(OfficeExecutorRow, instance_id) if instance_id else None
    return reg is not None and below(reg, now, (await current(s)).percent)


async def save(percent: float, expected_version: int) -> Reserve:
    async with get_session() as s:
        if (await current(s, lock=True)).version != expected_version:
            raise ReserveChanged
        saved = Reserve(percent, expected_version + 1)
        await studio_items.upsert(s, KIND, KEY, {**vars(saved)})
        await s.commit()
    return saved
