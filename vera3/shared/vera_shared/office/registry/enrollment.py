"""office_hello и office_state: регистрация исполнителя-экземпляра и его самоотчёт.

Принципал — из аутентификации, экземпляр и эпоха — из проверенного handle (E0). Статус
ready здесь не выставляется никогда: только проба (probing.py). Повторный hello той же
эпохи обновляет заявку клиента и не трогает статус; hello после resume (эпоха выросла)
сбрасывает готовность через `reconnect` SOL B."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.machine_leads import expire_before_contact
from vera_shared.office.name_book import remember_place
from vera_shared.office.ports.executor import ExecutorStatus, QuotaState, SelfStatus
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.passport import (
    Profile,
    apply_profile,
    passport_complete,
)
from vera_shared.office.registry.readiness import reconnect, self_report
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.rows import naive, naive_at, readiness_of, store_readiness
from vera_shared.office.registry.tiers import tier_of
from vera_shared.room.lease_check import LeaseIdentity, verified_for_update
from vera_shared.room.lease_instances import name_instance

READY_TTL_S = 180
MAX_CLAIMED_PROJECTS = 32


@dataclass(frozen=True)
class HelloClaim:
    runtime: str
    machine: str
    account: str | None
    projects_available: tuple[str, ...]
    max_parallel: int = 1
    registration_version: int = 1
    profile: Profile | None = None
    name: str | None = None
    session: str | None = None


def _now() -> datetime:
    return datetime.now(UTC)


async def before_pulse(s: AsyncSession, principal: str, instance: str) -> LeaseIdentity | None:
    """Не даём запоздалому пульсу реестра вернуть дежурство."""
    if instance is None:
        return None
    row = await verified_for_update(s, principal, instance)
    await expire_before_contact(s, row, naive_at(_now()))
    return LeaseIdentity(row.instance_id, row.epoch)


async def office_hello(principal: str, instance: str, claim: HelloClaim) -> dict[str, Any]:
    # Проверяем по имени из аутентифицированного соединения. Логины,
    # произвольные алиасы и соответствия из самой заявки не принимаются.
    if claim.registration_version not in (1, 2, 3):
        raise ValueError("unsupported registration version")
    checked = claim.registration_version >= 2
    if checked and (claim.account != principal or principal == "unknown"
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", principal)):
        raise ValueError("executor account unavailable")
    now = _now()
    projects = sorted(set(claim.projects_available))[:MAX_CLAIMED_PROJECTS]
    async with get_session() as s:
        if claim.name or claim.session:
            ident = await name_instance(s, principal, instance, claim.name, claim.session)
        else:
            ident = await before_pulse(s, principal, instance)
        if ident is None:
            raise ValueError("office_hello needs the instance handle from room_instance_hello")
        row = await repo.executor_for_update(s, ident.instance_id)
        kind = "hello"
        if row is None:
            row = OfficeExecutorRow(executor_id=ident.instance_id, principal=principal,
                                    status="enrolling", epoch=ident.epoch)
            s.add(row)
        elif not checked and await repo.checked_registration(s, ident.instance_id):
            raise ValueError("executor registration downgrade")
        elif ident.epoch != row.epoch:
            store_readiness(row, reconnect(readiness_of(row), ident.epoch))
            # A new epoch can use a different subscription. Never inherit its usage or identity.
            row.account_provider = row.account_label = row.plan = row.broker_account = None
            row.limits = row.limits_source = row.limits_measured_at = row.work = None
            kind = "reconnect"
        elif checked and row.account != claim.account and not await repo.report_only(s, row):
            raise ValueError("account change requires a new instance epoch")
        row.runtime, row.machine, row.account = claim.runtime, claim.machine, claim.account
        row.projects_available, row.max_parallel = projects, claim.max_parallel
        row.tier, row.last_seen_at = tier_of(principal), naive_at(now)
        complete = None
        if claim.profile is not None:  # MCP передаёт паспорт только в v3, серверный исполнитель — и в v1
            apply_profile(row, claim.profile)
        await remember_place(s, row)
        if claim.registration_version >= 3:
            complete = passport_complete(row)
        await s.flush()
        data = {"epoch": ident.epoch, "runtime": claim.runtime,
                "claimed_projects": projects, "account_checked": checked}
        if claim.registration_version >= 3:
            # v1/v2 пишут событие ровно как до A1; версию отмечаем только у v3.
            data["registration_version"] = claim.registration_version
        repo.add_event(s, row.executor_id, kind, naive_at(now), data)
        out = {"executor_id": row.executor_id, "epoch": row.epoch, "status": row.status,
               "tier": row.tier, "capabilities": [], "ready_ttl_s": READY_TTL_S,
               "projects_verified": [], "account_checked": checked}
        if complete is not None:
            # Только v3: ответ v1/v2 остаётся как на master.
            out["passport_complete"] = complete
        await s.commit()
    return out


async def office_state(principal: str, instance: str, status: SelfStatus,
                       quota_state: QuotaState | None,
                       quota_reset_at: datetime | None) -> ExecutorStatus:
    now = _now()
    async with get_session() as s:
        ident = await before_pulse(s, principal, instance)
        if ident is None:
            raise ValueError("office_state needs the instance handle from room_instance_hello")
        row = await repo.executor_for_update(s, ident.instance_id)
        if row is None or await repo.report_only(s, row):
            raise HelloRequired
        store_readiness(row, self_report(readiness_of(row), ident.epoch, status))
        # Совместимость со схемой 075 и маршрутизацией старых клиентов.
        # Отсутствующий отчёт остаётся пустым в журнале и в Пульте.
        row.quota_state, row.quota_reset_at = quota_state or "ok", naive(quota_reset_at)
        row.last_seen_at = naive_at(now)
        repo.add_event(s, row.executor_id, "state", naive_at(now),
                       {"status": status, "quota_state": quota_state, "epoch": ident.epoch})
        result: ExecutorStatus = row.status  # type: ignore[assignment]
        await s.commit()
    return result
