"""Паспорт исполнителя v3: профиль из office_hello v3 и самоотчёт office_report.

Всё заявлено самой сессией: модель, тариф, аккаунт (ярлык — email из самоотчёта, решение
владельца #12715), железо и окна лимитов.

Решение владельца (#13076 → #13143, «3 да»): исполнитель v3 без заявленной модели и
аккаунта не становится ready и не получает назначений, пока паспорт не заполнен.
v1 и v2 этим не затронуты. Остальные поля паспорта на готовность не влияют."""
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
    """Пустое поле не стирает прежнее: отчёт может прийти без части паспорта.

    Аккаунт — пара (провайдер, email) и меняется только целиком: новый email без
    провайдера не должен унаследовать провайдера прежнего аккаунта."""
    for name in ("model", "plan", "hardware"):
        value = getattr(profile, name)
        if value is not None:
            setattr(row, name, value)
    if profile.account_label is not None:
        row.account_label, row.account_provider = profile.account_label, profile.account_provider


def passport_complete(row: OfficeExecutorRow) -> bool:
    """Для готовности v3 нужны заявленная модель и ярлык аккаунта (email)."""
    model = row.model if isinstance(row.model, dict) else {}
    return bool(model.get("declared")) and bool(row.account_label)


async def passport_missing(s: Any, row: OfficeExecutorRow) -> bool:
    """True только для v3 с неполным паспортом; v1/v2 всегда False."""
    if passport_complete(row):
        return False
    return await repo.registration_version(s, row.executor_id) >= 3


def hold_not_ready(row: OfficeExecutorRow) -> None:
    """Неполный v3 не держим в ready: снимаем окно, проба выдаётся после заполнения."""
    if row.status == "ready":
        row.status, row.ready_until = "enrolling", None


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _measured_at(limits: list[dict[str, Any]] | None, now: datetime) -> datetime:
    stamps = [_aware(datetime.fromisoformat(w["measured_at"])) for w in limits or ()
              if w.get("measured_at")]
    return naive_at(max(stamps)) if stamps else naive_at(now)


def _snapshot(row: OfficeExecutorRow) -> dict[str, Any]:
    """Строка журнала — полный снимок паспорта после применения отчёта, а не дельта.

    Частичный отчёт (например, только лимиты) пишется вместе с уже известным профилем,
    поэтому любая строка за 14 дней самодостаточна: историю не нужно восстанавливать
    сложением предыдущих строк, а удаление старых строк её не портит."""
    return {"model": row.model, "plan": row.plan,
            "account": {"provider": row.account_provider, "label": row.account_label},
            "hardware": row.hardware, "limits": row.limits,
            "limits_source": row.limits_source, "work": row.work}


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
        repo.add_report(s, row.executor_id, at, _snapshot(row))
        await repo.prune_reports(s, row.executor_id, at - REPORT_RETENTION)
        out = {"executor_id": row.executor_id, "epoch": ident.epoch,
               "limits_measured_at": row.limits_measured_at.isoformat()
               if row.limits_measured_at else None}
        await s.commit()
    return out
