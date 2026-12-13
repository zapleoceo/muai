"""office_hello и office_state: регистрация исполнителя-экземпляра и его самоотчёт.

Принципал — из аутентификации, экземпляр и эпоха — из проверенного handle (E0). Статус
ready здесь не выставляется никогда: только проба (probing.py). Повторный hello той же
эпохи обновляет заявку клиента и не трогает статус; hello после resume (эпоха выросла)
сбрасывает готовность через `reconnect` SOL B."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.ports.executor import ExecutorStatus, QuotaState, SelfStatus
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.readiness import reconnect, self_report
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.rows import naive, naive_at, readiness_of, store_readiness
from vera_shared.office.registry.tiers import tier_of
from vera_shared.room.lease_instances import resolve_instance

READY_TTL_S = 180
MAX_CLAIMED_PROJECTS = 32


@dataclass(frozen=True)
class HelloClaim:
    runtime: str
    machine: str
    account: str | None
    projects_available: tuple[str, ...]
    max_parallel: int = 1


def _now() -> datetime:
    return datetime.now(UTC)


async def office_hello(principal: str, instance: str, claim: HelloClaim) -> dict[str, Any]:
    now = _now()
    projects = sorted(set(claim.projects_available))[:MAX_CLAIMED_PROJECTS]
    async with get_session() as s:
        ident = await resolve_instance(s, principal, instance)
        if ident is None:
            raise ValueError("office_hello needs the instance handle from room_instance_hello")
        row = await repo.executor_for_update(s, ident.instance_id)
        kind = "hello"
        if row is None:
            row = OfficeExecutorRow(executor_id=ident.instance_id, principal=principal,
                                    status="enrolling", epoch=ident.epoch)
            s.add(row)
        elif ident.epoch != row.epoch:
            store_readiness(row, reconnect(readiness_of(row), ident.epoch))
            kind = "reconnect"
        row.runtime, row.machine, row.account = claim.runtime, claim.machine, claim.account
        row.projects_available, row.max_parallel = projects, claim.max_parallel
        row.tier, row.last_seen_at = tier_of(principal), naive_at(now)
        await s.flush()
        repo.add_event(s, row.executor_id, kind, naive_at(now),
                       {"epoch": ident.epoch, "runtime": claim.runtime,
                        "claimed_projects": projects})
        out = {"executor_id": row.executor_id, "epoch": row.epoch, "status": row.status,
               "tier": row.tier, "capabilities": [], "ready_ttl_s": READY_TTL_S,
               "projects_verified": []}
        await s.commit()
    return out


async def office_state(principal: str, instance: str, status: SelfStatus,
                       quota_state: QuotaState,
                       quota_reset_at: datetime | None) -> ExecutorStatus:
    now = _now()
    async with get_session() as s:
        ident = await resolve_instance(s, principal, instance)
        if ident is None:
            raise ValueError("office_state needs the instance handle from room_instance_hello")
        row = await repo.executor_for_update(s, ident.instance_id)
        if row is None:
            raise HelloRequired
        store_readiness(row, self_report(readiness_of(row), ident.epoch, status))
        row.quota_state, row.quota_reset_at = quota_state, naive(quota_reset_at)
        row.last_seen_at = naive_at(now)
        repo.add_event(s, row.executor_id, "state", naive_at(now),
                       {"status": status, "quota_state": quota_state})
        result: ExecutorStatus = row.status  # type: ignore[assignment]
        await s.commit()
    return result
