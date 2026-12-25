"""SQL реестра исполнителей: строки под блокировкой, пробы эпохи, журнал, снимок."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_access import OfficeAccessResultRow
from vera_shared.db.models_office_registry import (
    OfficeExecutorEventRow,
    OfficeExecutorReportRow,
    OfficeExecutorRow,
    OfficeProbeRow,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow


async def executor_for_update(s: AsyncSession, executor_id: str) -> OfficeExecutorRow | None:
    return (await s.execute(select(OfficeExecutorRow).where(
        OfficeExecutorRow.executor_id == executor_id).with_for_update())).scalar_one_or_none()


def add_event(s: AsyncSession, executor_id: str, kind: str, at: datetime,
              data: dict[str, Any] | None = None) -> None:
    s.add(OfficeExecutorEventRow(executor_id=executor_id, kind=kind, at=at, data=data or {}))


def add_report(s: AsyncSession, executor_id: str, at: datetime, body: dict[str, Any]) -> OfficeExecutorReportRow:
    row = OfficeExecutorReportRow(executor_id=executor_id, at=at, body=body)
    s.add(row)
    return row


async def prune_reports(s: AsyncSession, executor_id: str, before: datetime) -> None:
    await s.execute(delete(OfficeExecutorReportRow).where(
        OfficeExecutorReportRow.executor_id == executor_id, OfficeExecutorReportRow.at < before))


async def report_only(s: AsyncSession, row: OfficeExecutorRow) -> bool:
    """A Room passport has no Office enrollment or project access."""
    if row.runtime != "Room MCP":
        return False
    event = OfficeExecutorEventRow
    return await s.scalar(select(event.id).where(event.executor_id == row.executor_id,
                          event.kind.in_(("hello", "reconnect"))).limit(1)) is None


async def checked_registration(s: AsyncSession, executor_id: str) -> bool:
    """Для уже обновлённого экземпляра не разрешаем откат к неподтверждённой заявке."""
    event = OfficeExecutorEventRow
    data = await s.scalar(select(event.data).where(
        event.executor_id == executor_id, event.kind.in_(("hello", "reconnect"))
    ).order_by(event.id.desc()).limit(1))
    return (data or {}).get("account_checked") is True


async def registration_version(s: AsyncSession, executor_id: str) -> int:
    """Версия последнего hello/reconnect: 3 пишется явно, v1/v2 — по account_checked."""
    event = OfficeExecutorEventRow
    data = await s.scalar(select(event.data).where(
        event.executor_id == executor_id, event.kind.in_(("hello", "reconnect"))
    ).order_by(event.id.desc()).limit(1)) or {}
    return int(data.get("registration_version") or (2 if data.get("account_checked") else 1))


async def probe_for_update(s: AsyncSession, probe_id: str) -> OfficeProbeRow | None:
    return (await s.execute(select(OfficeProbeRow).where(
        OfficeProbeRow.probe_id == probe_id).with_for_update())).scalar_one_or_none()


async def open_probe(s: AsyncSession, executor_id: str, epoch: int) -> OfficeProbeRow | None:
    """Последняя неотвеченная проба эпохи — единственная, на которую принимается ответ."""
    return (await s.execute(select(OfficeProbeRow).where(
        OfficeProbeRow.executor_id == executor_id, OfficeProbeRow.epoch == epoch,
        OfficeProbeRow.state == "sent",
    ).order_by(OfficeProbeRow.sent_at.desc()).limit(1).with_for_update())).scalar_one_or_none()


async def probe_event(s: AsyncSession, executor_id: str, probe_id: str,
                      kind: str) -> OfficeExecutorEventRow | None:
    rows = (await s.execute(select(OfficeExecutorEventRow).where(
        OfficeExecutorEventRow.executor_id == executor_id, OfficeExecutorEventRow.kind == kind,
    ).order_by(OfficeExecutorEventRow.id.desc()))).scalars()
    return next((r for r in rows if (r.data or {}).get("probe_id") == probe_id), None)


async def probes_issued(s: AsyncSession, executor_id: str, epoch: int) -> tuple[int, datetime | None]:
    count, last = (await s.execute(select(func.count(), func.max(OfficeProbeRow.sent_at)).where(
        OfficeProbeRow.executor_id == executor_id, OfficeProbeRow.epoch == epoch))).one()
    return int(count), last


async def current_executors(s: AsyncSession, *, principals: frozenset[str] | None = None
                            ) -> Sequence[OfficeExecutorRow]:
    """Не отключённые исполнители, чей статус выставлен при текущей эпохе экземпляра."""
    q = (select(OfficeExecutorRow)
         .join(RoomLeaseInstanceRow,
               RoomLeaseInstanceRow.instance_id == OfficeExecutorRow.executor_id)
         .where(OfficeExecutorRow.status != "disabled",
                OfficeExecutorRow.epoch == RoomLeaseInstanceRow.epoch)
         .order_by(OfficeExecutorRow.executor_id))
    if principals is not None:
        q = q.where(OfficeExecutorRow.principal.in_(sorted(principals)))
    return (await s.execute(q)).scalars().all()


async def pick_executors(s: AsyncSession, room: str, now: datetime
                         ) -> Sequence[OfficeExecutorRow]:
    """current_executors для подбора, но без мёртвого хвоста реестра (миграция 141).

    Берутся только те, кто может повлиять на подбор: срок готовности не истёк, или есть
    неистёкший результат проверки доступа в комнате (без него проекта у исполнителя нет,
    а с ним мёртвый исполнитель даёт ответ none_free вместо no_access — как и раньше).
    Отключённые и записи прошлых эпох (архив) не попадают, как в current_executors."""
    alive = (select(OfficeExecutorRow.executor_id)
             .where(OfficeExecutorRow.ready_until > now)
             .union(select(OfficeAccessResultRow.instance_id).where(
                 OfficeAccessResultRow.room == room, OfficeAccessResultRow.expires_at > now))
             .subquery())
    q = (select(OfficeExecutorRow)
         .join(RoomLeaseInstanceRow,
               RoomLeaseInstanceRow.instance_id == OfficeExecutorRow.executor_id)
         .where(OfficeExecutorRow.executor_id.in_(select(alive.c.executor_id)),
                OfficeExecutorRow.status != "disabled",
                OfficeExecutorRow.epoch == RoomLeaseInstanceRow.epoch)
         .order_by(OfficeExecutorRow.executor_id))
    return (await s.execute(q)).scalars().all()


async def executors_with_leases(s: AsyncSession, executor_ids: list[str], now: datetime
                                ) -> list[tuple[OfficeExecutorRow, int]]:
    """Текущее состояние названных исполнителей и число их живых аренд одним запросом.
    Отключённые и записи прошлых эпох не попадают, как в current_executors."""
    if not executor_ids:
        return []
    leases = (select(func.count()).select_from(RoomTaskRow)
              .where(RoomTaskRow.holder_instance == OfficeExecutorRow.executor_id,
                     RoomTaskRow.lease_until > now)
              .correlate(OfficeExecutorRow).scalar_subquery())
    q = (select(OfficeExecutorRow, leases)
         .join(RoomLeaseInstanceRow,
               RoomLeaseInstanceRow.instance_id == OfficeExecutorRow.executor_id)
         .where(OfficeExecutorRow.executor_id.in_(executor_ids),
                OfficeExecutorRow.status != "disabled",
                OfficeExecutorRow.epoch == RoomLeaseInstanceRow.epoch)
         .order_by(OfficeExecutorRow.executor_id))
    return [(row, int(n)) for row, n in (await s.execute(q)).all()]


async def live_leases(s: AsyncSession, executor_ids: list[str], now: datetime) -> dict[str, int]:
    if not executor_ids:
        return {}
    rows = (await s.execute(select(RoomTaskRow.holder_instance, func.count()).where(
        RoomTaskRow.holder_instance.in_(executor_ids), RoomTaskRow.lease_until > now,
    ).group_by(RoomTaskRow.holder_instance))).all()
    return {executor_id: int(n) for executor_id, n in rows}
