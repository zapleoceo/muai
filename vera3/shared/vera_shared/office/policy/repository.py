"""SQL ограничителей: режимы, срабатывания, журнал версий настроек."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_guards import (
    OfficeGuardChangeRow,
    OfficeGuardHitRow,
    OfficeGuardRow,
)
from vera_shared.office.policy.action import DEFAULT_MODE, GuardAction, GuardHit, GuardMode

SYSTEM_ACTOR = "system"
SEED_REASON = "E7 default: observe"


async def ensure_guards(s: AsyncSession, keys: Iterable[str]) -> None:
    """Ключи каталога без строки получают observe v1; гонку двух вставок решает PK."""
    wanted = set(keys)
    have = set((await s.execute(select(OfficeGuardRow.guard_key).where(
        OfficeGuardRow.guard_key.in_(wanted)))).scalars())
    for key in sorted(wanted - have):
        try:
            async with s.begin_nested():
                s.add(OfficeGuardRow(guard_key=key, mode=DEFAULT_MODE, version=1,
                                     changed_by=SYSTEM_ACTOR, reason=SEED_REASON))
                await s.flush()
                s.add(OfficeGuardChangeRow(guard_key=key, version=1, mode=DEFAULT_MODE,
                                           changed_by=SYSTEM_ACTOR, reason=SEED_REASON))
                await s.flush()
        except IntegrityError:
            continue


async def guard_rows(s: AsyncSession) -> list[OfficeGuardRow]:
    return list((await s.execute(select(OfficeGuardRow).order_by(
        OfficeGuardRow.guard_key))).scalars())


async def guard_for_update(s: AsyncSession, key: str) -> OfficeGuardRow | None:
    return (await s.execute(select(OfficeGuardRow).where(
        OfficeGuardRow.guard_key == key).with_for_update())).scalar_one_or_none()


async def insert_hits(s: AsyncSession, action: GuardAction, hits: Iterable[GuardHit]) -> None:
    for hit in hits:
        s.add(OfficeGuardHitRow(
            guard_key=hit.guard_key, mode=hit.mode, room=action.room, task_id=action.task_id,
            actor=action.actor, action=action.kind, would_block=True,
            data={"reason": hit.reason, "facts": action.facts.journal()}))
    await s.flush()


async def apply_change(s: AsyncSession, row: OfficeGuardRow, mode: GuardMode, *,
                       changed_by: str, reason: str, rollback_of: int | None) -> None:
    prev = row.mode
    row.mode, row.version = mode, row.version + 1
    row.changed_by, row.reason, row.updated_at = changed_by, reason, func.now()
    s.add(OfficeGuardChangeRow(guard_key=row.guard_key, version=row.version, mode=mode,
                               prev_mode=prev, changed_by=changed_by, reason=reason,
                               rollback_of=rollback_of))
    await s.flush()


async def change_at(s: AsyncSession, key: str, version: int) -> OfficeGuardChangeRow | None:
    return (await s.execute(select(OfficeGuardChangeRow).where(
        OfficeGuardChangeRow.guard_key == key,
        OfficeGuardChangeRow.version == version))).scalar_one_or_none()


async def changes(s: AsyncSession, key: str, limit: int) -> list[OfficeGuardChangeRow]:
    return list((await s.execute(select(OfficeGuardChangeRow).where(
        OfficeGuardChangeRow.guard_key == key).order_by(
            OfficeGuardChangeRow.version.desc()).limit(limit))).scalars())


async def hits(s: AsyncSession, key: str | None, since: datetime | None,
               limit: int, before_id: int | None = None) -> list[OfficeGuardHitRow]:
    query = select(OfficeGuardHitRow)
    if key is not None:
        query = query.where(OfficeGuardHitRow.guard_key == key)
    if since is not None:
        query = query.where(OfficeGuardHitRow.at >= since)
    if before_id is not None:
        query = query.where(OfficeGuardHitRow.id < before_id)
    return list((await s.execute(query.order_by(OfficeGuardHitRow.id.desc()).limit(limit)))
                .scalars())
