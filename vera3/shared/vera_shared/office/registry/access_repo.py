"""SQL проверки доступа исполнителем (миграция 077): workspace владельца, пробы под
FOR UPDATE, результаты и серверная правда об исполнителе и допуске."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import Select, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_access import (
    OfficeAccessProbeRow,
    OfficeAccessResultRow,
    OfficeAccessWorkspaceRow,
)
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_office_routing import OfficeProjectGrantRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.routing import policy_repo

RESULT_KEY = ("room", "instance_id", "project_key")


async def workspace(s: AsyncSession, workspace_id: str) -> OfficeAccessWorkspaceRow | None:
    return await s.get(OfficeAccessWorkspaceRow, workspace_id)


async def live_workspace_id(s: AsyncSession, room: str, project: str, principal: str,
                            instance_id: str) -> str | None:
    """Единственная живая запись владельца для машины исполнителя; иначе None."""
    row = OfficeAccessWorkspaceRow
    found = (await s.execute(select(row.workspace_id).join(
        OfficeExecutorRow, OfficeExecutorRow.machine == row.machine).where(
        OfficeExecutorRow.executor_id == instance_id, row.room == room,
        row.project_key == project, row.principal == principal, row.revoked_at.is_(None)
    ))).scalars().all()
    return found[0] if len(found) == 1 else None


async def workspace_for_update(s: AsyncSession, workspace_id: str
                               ) -> OfficeAccessWorkspaceRow | None:
    return (await s.execute(select(OfficeAccessWorkspaceRow).where(
        OfficeAccessWorkspaceRow.workspace_id == workspace_id).with_for_update()
    )).scalar_one_or_none()


async def all_workspaces(s: AsyncSession) -> Sequence[OfficeAccessWorkspaceRow]:
    return (await s.execute(select(OfficeAccessWorkspaceRow).order_by(
        OfficeAccessWorkspaceRow.created_at, OfficeAccessWorkspaceRow.workspace_id)
    )).scalars().all()


def _current_executor_query() -> Select[tuple[OfficeExecutorRow]]:
    return (select(OfficeExecutorRow)
            .join(RoomLeaseInstanceRow,
                  RoomLeaseInstanceRow.instance_id == OfficeExecutorRow.executor_id)
            .where(OfficeExecutorRow.status != "disabled",
                   OfficeExecutorRow.epoch == RoomLeaseInstanceRow.epoch,
                   OfficeExecutorRow.principal == RoomLeaseInstanceRow.principal))


async def current_executor(s: AsyncSession, instance_id: str) -> OfficeExecutorRow | None:
    """Исполнитель, чей статус выставлен при текущей эпохе экземпляра; иначе None."""
    return (await s.execute(_current_executor_query().where(
        OfficeExecutorRow.executor_id == instance_id))).scalar_one_or_none()


async def grant_version(s: AsyncSession, room: str, project: str) -> int | None:
    row = await policy_repo.current_grant(s, room, project)
    return row.version if row is not None else None


async def probe_for_update(s: AsyncSession, nonce_sha256: str) -> OfficeAccessProbeRow | None:
    return (await s.execute(select(OfficeAccessProbeRow).where(
        OfficeAccessProbeRow.nonce_sha256 == nonce_sha256).with_for_update()
    )).scalar_one_or_none()


async def sweep_probes(s: AsyncSession, now: datetime, keep: int) -> None:
    """Истёкшие и использованные пробы не нужны: повтор их всё равно не найдёт."""
    await s.execute(delete(OfficeAccessProbeRow).where(
        (OfficeAccessProbeRow.expires_at <= now) | OfficeAccessProbeRow.used_at.is_not(None)))
    pending = (await s.execute(select(func.count()).select_from(
        OfficeAccessProbeRow))).scalar_one()
    if pending > keep:
        oldest = select(OfficeAccessProbeRow.nonce_sha256).order_by(
            OfficeAccessProbeRow.issued_at).limit(pending - keep)
        await s.execute(delete(OfficeAccessProbeRow).where(
            OfficeAccessProbeRow.nonce_sha256.in_(oldest)))


async def upsert_result(s: AsyncSession, values: dict[str, object]) -> None:
    insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(OfficeAccessResultRow).values(**values)
    await s.execute(stmt.on_conflict_do_update(
        index_elements=list(RESULT_KEY),
        set_={k: stmt.excluded[k] for k in values if k not in RESULT_KEY}))


async def results_of(s: AsyncSession, room: str, instance_id: str, epoch: int, now: datetime,
                     *, for_share: bool = False) -> Sequence[OfficeAccessResultRow]:
    q = (select(OfficeAccessResultRow).where(
        OfficeAccessResultRow.room == room, OfficeAccessResultRow.instance_id == instance_id,
        OfficeAccessResultRow.epoch == epoch, OfficeAccessResultRow.expires_at > now,
    ).order_by(OfficeAccessResultRow.project_key))
    if for_share:
        q = q.with_for_update(read=True)
    return (await s.execute(q)).scalars().all()


async def live_results(s: AsyncSession, room: str, now: datetime
                       ) -> Sequence[OfficeAccessResultRow]:
    """Неистёкшие результаты всей комнаты одним запросом."""
    return (await s.execute(select(OfficeAccessResultRow).where(
        OfficeAccessResultRow.room == room, OfficeAccessResultRow.expires_at > now,
    ))).scalars().all()


async def proven_results(s: AsyncSession, room: str, now: datetime
                         ) -> Sequence[tuple[str, int, str]]:
    """(instance_id, epoch, project_key) живых результатов комнаты, чьи привязки держатся.

    Те же условия, что access_truth.binding_holds, но одним запросом на всю комнату:
    workspace не отозван и совпадает по комнате, проекту, репозиторию и принципалу;
    версия допуска текущая (наибольшая); экземпляр текущий с той же эпохой и принципалом;
    машина исполнителя та, за которой закреплён workspace."""
    result, ws, executor = OfficeAccessResultRow, OfficeAccessWorkspaceRow, OfficeExecutorRow
    grant = OfficeProjectGrantRow
    latest = (select(func.max(grant.version))
              .where(grant.room == result.room, grant.project == result.project_key)
              .correlate(result).scalar_subquery())
    q = (select(result.instance_id, result.epoch, result.project_key)
         .join(ws, ws.workspace_id == result.workspace_id)
         .join(executor, executor.executor_id == result.instance_id)
         .join(RoomLeaseInstanceRow,
               RoomLeaseInstanceRow.instance_id == executor.executor_id)
         .where(result.room == room, result.expires_at > now,
                ws.revoked_at.is_(None), ws.room == result.room,
                ws.project_key == result.project_key, ws.repo == result.repo,
                ws.principal == result.principal,
                executor.status != "disabled",
                executor.epoch == RoomLeaseInstanceRow.epoch,
                executor.principal == RoomLeaseInstanceRow.principal,
                executor.principal == result.principal, executor.epoch == result.epoch,
                executor.machine == ws.machine,
                result.grant_version == latest)
         .order_by(result.instance_id, result.project_key))
    return [(i, int(e), p) for i, e, p in (await s.execute(q)).all()]


async def forget_project_result(s: AsyncSession, room: str, instance_id: str,
                                project: str) -> None:
    await s.execute(delete(OfficeAccessResultRow).where(
        OfficeAccessResultRow.room == room, OfficeAccessResultRow.instance_id == instance_id,
        OfficeAccessResultRow.project_key == project))


async def forget_workspace_results(s: AsyncSession, workspace_id: str) -> None:
    await s.execute(delete(OfficeAccessProbeRow).where(
        OfficeAccessProbeRow.workspace_id == workspace_id))
    await s.execute(delete(OfficeAccessResultRow).where(
        OfficeAccessResultRow.workspace_id == workspace_id))
