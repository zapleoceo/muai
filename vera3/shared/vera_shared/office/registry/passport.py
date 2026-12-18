"""Паспорт исполнителя v3: профиль из office_hello v3 и самоотчёт office_report.

Всё заявлено самой сессией: модель, тариф, аккаунт (ярлык — email из самоотчёта, решение
владельца #12715), железо и окна лимитов. На статус, готовность и маршрутизацию не влияет."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.rows import naive_at
from vera_shared.room.lease_instances import resolve_instance

REPORT_RETENTION = timedelta(days=14)


@dataclass(frozen=True)
class Profile:
    model: dict[str, Any] | None = None
    plan: str | None = None
    account_label: str | None = None
    account_provider: str | None = None
    hardware: dict[str, Any] | None = None


@dataclass(frozen=True)
class UsageReport:
    profile: Profile = field(default_factory=Profile)
    limits: list[dict[str, Any]] | None = None
    limits_source: str = "unknown"
    work: list[dict[str, Any]] = field(default_factory=list)


def apply_profile(row: OfficeExecutorRow, profile: Profile) -> None:
    """Пустое поле не стирает прежнее: отчёт может прийти без части паспорта."""
    for name in ("model", "plan", "account_label", "account_provider", "hardware"):
        value = getattr(profile, name)
        if value is not None:
            setattr(row, name, value)


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _measured_at(limits: list[dict[str, Any]] | None, now: datetime) -> datetime:
    stamps = [_aware(datetime.fromisoformat(w["measured_at"])) for w in limits or ()
              if w.get("measured_at")]
    return naive_at(max(stamps)) if stamps else naive_at(now)


def _body(report: UsageReport) -> dict[str, Any]:
    p = report.profile
    return {"model": p.model, "plan": p.plan,
            "account": {"provider": p.account_provider, "label": p.account_label},
            "hardware": p.hardware, "limits": report.limits,
            "limits_source": report.limits_source, "work": report.work}


async def office_report(principal: str, instance: str, report: UsageReport) -> dict[str, Any]:
    now = datetime.now(UTC)
    at = naive_at(now)
    async with get_session() as s:
        ident = await resolve_instance(s, principal, instance)
        if ident is None:
            raise ValueError("office_report needs the instance handle from room_instance_hello")
        row = await repo.executor_for_update(s, ident.instance_id)
        if row is None:
            raise HelloRequired
        apply_profile(row, report.profile)
        row.limits, row.limits_source = report.limits, report.limits_source
        row.limits_measured_at = _measured_at(report.limits, now) if report.limits else None
        row.work, row.last_seen_at = report.work, at
        repo.add_report(s, row.executor_id, at, _body(report))
        await repo.prune_reports(s, row.executor_id, at - REPORT_RETENTION)
        out = {"executor_id": row.executor_id, "epoch": ident.epoch,
               "limits_measured_at": row.limits_measured_at.isoformat()
               if row.limits_measured_at else None}
        await s.commit()
    return out
