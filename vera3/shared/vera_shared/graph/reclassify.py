"""Служебный ящик: тип и имя меняются одной транзакцией под блокировкой личности.

Блокировка — `FOR UPDATE` строки `entities`, ДО чтения алиасов. Вставка алиаса
строку чужих алиасов не трогает, её держит только внешний ключ: проверка
`entity_aliases.entity_id` берёт у сущности `FOR KEY SHARE`, а с ним конфликтует
`FOR UPDATE`, но НЕ `FOR NO KEY UPDATE`. Поэтому режим слабее пропустил бы новый
алиас между проверкой и записью. Уже имеющиеся алиасы блокируются отдельно: их
удаление строку сущности не задевает. Алиасы читаются вторым запросом — в READ
COMMITTED он видит всё, что закоммитили, пока мы ждали первую блокировку.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_graph import EntityAliasRow, EntityRow


class ReclassifyRefused(Exception):
    """Сущность не та, что ожидалась: ничего не записано."""


async def _locked(s: AsyncSession, entity_id: int) -> EntityRow:
    row = (await s.execute(
        select(EntityRow).where(EntityRow.id == entity_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None:
        raise ReclassifyRefused(f"сущности {entity_id} уже нет")
    return row


async def _identity(s: AsyncSession, row: EntityRow) -> dict[str, Any]:
    aliases = (await s.execute(
        select(EntityAliasRow).where(EntityAliasRow.entity_id == row.id)
        .order_by(EntityAliasRow.id).with_for_update()
        .execution_options(populate_existing=True))).scalars()
    return {"type": row.type, "name": row.name, "attributes": row.attributes or {},
            "aliases": sorted(f"{a.source}:{a.identifier}" for a in aliases)}


async def reclassify(s: AsyncSession, action: dict[str, Any]) -> dict[str, Any]:
    """Сверить сущность с планом и записать тип и имя; коммит — за вызывающим.

    → отчёт для отката `{entity_id, old, new}`."""
    row = await _locked(s, action["entity"])
    now, expected = await _identity(s, row), action["expect"]
    if changed := sorted(k for k in now if now[k] != expected.get(k)):
        raise ReclassifyRefused(f"сущность {row.id} изменилась после плана: {', '.join(changed)}")
    old = {"type": row.type, "name": row.name}
    row.type, row.name = action["new_type"], action["new_name"]
    await s.flush()
    return {"entity_id": row.id, "old": old, "new": {"type": row.type, "name": row.name}}


async def undo_reclassify(s: AsyncSession, report: dict[str, Any]) -> bool:
    """Вернуть прежние тип и имя. False — они уже прежние (применение не дошло до
    коммита или откат прервался после него). Правку, сделанную после применения,
    не затирает: `ReclassifyRefused`."""
    row = await _locked(s, report["entity_id"])
    now = {"type": row.type, "name": row.name}
    if now == report["old"]:
        return False
    if now != report["new"]:
        raise ReclassifyRefused(f"сущность {row.id} правили после применения — не затираю")
    row.type, row.name = report["old"]["type"], report["old"]["name"]
    await s.flush()
    return True
