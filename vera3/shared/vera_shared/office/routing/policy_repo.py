"""SQL политики маршрутизации: версии допусков проектов (только дописывание) и правила.
Проект везде сравнивается по каноническому ключу (access_key)."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_routing import OfficeProjectGrantRow, OfficeRoutingRuleRow
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key, access_names


class GrantVersionConflict(RuntimeError):
    """Параллельная запись заняла ту же версию допуска; повторите с новой версией."""


async def current_grant(s: AsyncSession, room: str, project: str) -> OfficeProjectGrantRow | None:
    return (await s.execute(
        select(OfficeProjectGrantRow)
        .where(OfficeProjectGrantRow.room == room, OfficeProjectGrantRow.project == access_key(project))
        .order_by(OfficeProjectGrantRow.version.desc()).limit(1)
    )).scalar_one_or_none()


async def grant_history(s: AsyncSession, room: str, project: str) -> Sequence[OfficeProjectGrantRow]:
    """Прежние ключи идут первыми: они только журнал, действует последняя версия access_key."""
    row, key = OfficeProjectGrantRow, access_key(project)
    return (await s.execute(
        select(row).where(row.room == room, row.project.in_(access_names(project)))
        .order_by(case((row.project == key, 1), else_=0), row.project, row.version)
    )).scalars().all()


async def append_grant(s: AsyncSession, *, room: str, project: str, principals: list[str],
                       changed_by: str, reason: str) -> int:
    """Новая версия = max + 1; гонка двух записей упирается в PK (room, project, version).
    Исключительная блокировка политики: отзыв ждёт идущий accept (policy_lock)."""
    await hold_policy(s, exclusive=True)
    latest = (await s.execute(
        select(func.max(OfficeProjectGrantRow.version))
        .where(OfficeProjectGrantRow.room == room, OfficeProjectGrantRow.project == access_key(project))
    )).scalar_one_or_none()
    version = (latest or 0) + 1
    s.add(OfficeProjectGrantRow(room=room, project=access_key(project), version=version,
                                principals=principals, changed_by=changed_by, reason=reason))
    try:
        await s.flush()
    except IntegrityError as exc:
        raise GrantVersionConflict(f"grant version {version} of {room}/{project} is taken") from exc
    return version


async def active_rules(s: AsyncSession, task_type: str) -> Sequence[OfficeRoutingRuleRow]:
    return (await s.execute(
        select(OfficeRoutingRuleRow)
        .where(OfficeRoutingRuleRow.task_type == task_type, OfficeRoutingRuleRow.active.is_(True))
        .order_by(OfficeRoutingRuleRow.version)
    )).scalars().all()


async def append_rule(s: AsyncSession, *, task_type: str, candidates: list[str],
                      changed_by: str, reason: str) -> int:
    """Новая активная версия правила (max + 1) под исключительной блокировкой политики;
    маршрутизация берёт старшую активную. Правила меняются только так, не прямым SQL."""
    await hold_policy(s, exclusive=True)
    latest = (await s.execute(select(func.max(OfficeRoutingRuleRow.version)).where(
        OfficeRoutingRuleRow.task_type == task_type))).scalar_one_or_none()
    version = (latest or 0) + 1
    s.add(OfficeRoutingRuleRow(version=version, task_type=task_type, candidates=candidates,
                               changed_by=changed_by, reason=reason))
    await s.flush()
    return version


def principals_of(row: OfficeProjectGrantRow | None) -> frozenset[str]:
    """Битая запись (не список строк) — «никому», не исключение в горячем пути."""
    raw: Any = row.principals if row is not None else None
    if not isinstance(raw, list) or not all(isinstance(p, str) and p for p in raw):
        return frozenset()
    return frozenset(raw)
