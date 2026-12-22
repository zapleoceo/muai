"""Паспорт исполнителя v3: профиль из office_hello v3 и самоотчёт office_report.

Всё заявлено самой сессией: модель, тариф, аккаунт (ярлык — email из самоотчёта, решение
владельца #12715), железо и окна лимитов.

Для v3 обязательна модель. Ярлык провайдера необязателен и не заменяет
проверку принципала, пробы и проектных допусков.
v1 и v2 этим не затронуты. Остальные поля паспорта на готовность не влияют."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.rows import naive_at
from vera_shared.room.lease_instances import verified_for_update
from vera_shared.room.passport_poll import schedule

REPORT_RETENTION = timedelta(days=14)


class RuntimeSettings(BaseModel):
    """Client declaration of local controls, never an Office permission or write capability."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    client: Literal["codex-desktop", "codex-cli", "claude-code", "claude-desktop", "other"]
    prompt: Literal["local", "unavailable", "unknown"] = "unknown"
    tools: Literal["local", "unavailable", "unknown"] = "unknown"
    connectors: Literal["local", "unavailable", "unknown"] = "unknown"


@dataclass(frozen=True)
class Profile:
    model: dict[str, Any] | None = None
    plan: str | None = None
    account_label: str | None = None
    account_provider: str | None = None
    hardware: dict[str, Any] | None = None
    #: имя учётки AIbroker (owner, claude-2) у серверного исполнителя; не email
    broker_account: str | None = None


@dataclass(frozen=True)
class UsageReport:
    profile: Profile = field(default_factory=Profile)
    limits: list[dict[str, Any]] | None = None
    limits_source: str = "unknown"
    work: list[dict[str, Any]] = field(default_factory=list)
    runtime_settings: RuntimeSettings | None = None


def apply_profile(row: OfficeExecutorRow, profile: Profile) -> None:
    """Пустое поле не стирает прежнее: отчёт может прийти без части паспорта.

    Аккаунт — пара (провайдер, email) и меняется только целиком: новый email без
    провайдера не должен унаследовать провайдера прежнего аккаунта."""
    for name in ("model", "plan", "hardware"):
        value = getattr(profile, name)
        if value is not None:
            setattr(row, name, value)
    if profile.account_label is not None:
        if (row.account_label, row.account_provider) != (profile.account_label, profile.account_provider):
            row.limits = row.limits_source = row.limits_measured_at = None
        row.account_label, row.account_provider = profile.account_label, profile.account_provider
    if profile.broker_account is not None:
        if row.broker_account != profile.broker_account:  # лимиты другой учётки не наследуются
            row.limits = row.limits_source = row.limits_measured_at = None
        row.broker_account = profile.broker_account


def passport_complete(row: OfficeExecutorRow) -> bool:
    """Для допуска к пробе v3 нужна заявленная модель."""
    model = row.model if isinstance(row.model, dict) else {}
    return isinstance(model.get("declared"), str) and bool(model["declared"].strip())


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
            "broker_account": row.broker_account,
            "hardware": row.hardware, "limits": row.limits,
            "limits_source": row.limits_source, "work": row.work}


async def office_report(principal: str, instance: str, report: UsageReport, *,
                        room_only: bool = False) -> dict[str, Any]:
    async with get_session() as s:
        ident = await verified_for_update(s, principal, instance)
        now = datetime.now(UTC)
        at = naive_at(now)
        row = await repo.executor_for_update(s, ident.instance_id)
        if row is None or row.epoch != ident.epoch:
            if not room_only or (row is not None and not await repo.report_only(s, row)):
                raise HelloRequired
            if row is None:
                row = OfficeExecutorRow(executor_id=ident.instance_id, principal=principal,
                                        runtime="Room MCP", machine="",
                                        status="enrolling", epoch=ident.epoch)
                s.add(row)
                await s.flush()
            else:
                row.epoch = ident.epoch
                row.model = row.hardware = row.plan = None
                row.account_label = row.account_provider = row.broker_account = None
                row.machine = ""
            repo.add_event(s, row.executor_id, "room_report", at, {"epoch": ident.epoch})
        if row.runtime == "Room MCP" and await repo.report_only(s, row):
            row.machine = (report.profile.hardware or {}).get("name") or row.machine
        if room_only:
            ident.last_seen_at = at
        schedule(ident, at, reported=True)
        apply_profile(row, report.profile)
        row.limits, row.limits_source = report.limits, report.limits_source
        row.limits_measured_at = _measured_at(report.limits, now) if report.limits else None
        row.work, row.last_seen_at = report.work, at
        snapshot = _snapshot(row)
        if room_only and report.runtime_settings is not None:
            snapshot["runtime_settings"] = {
                "epoch": ident.epoch,
                "declaration": report.runtime_settings.model_dump(),
            }
        private_report = repo.add_report(s, row.executor_id, at, snapshot)
        await repo.prune_reports(s, row.executor_id, at - REPORT_RETENTION)
        info = ident.client_info or {}
        out: dict[str, Any] = {"executor_id": row.executor_id, "epoch": ident.epoch,
               "limits_measured_at": row.limits_measured_at.isoformat()
               if row.limits_measured_at else None}
        if room_only:
            await s.flush()
            out["passport_receipt"] = {
                "recorded": True, "report_id": private_report.id, "recorded_at": now.isoformat(),
                "rules_version": info.get("rules_version") if info.get("rules_epoch") == ident.epoch else None,
            }
        await s.commit()
    return out
