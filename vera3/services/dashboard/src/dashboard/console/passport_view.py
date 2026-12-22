"""Паспорт v3 в сводке: самоотчёт сессии о модели, тарифе, аккаунте, железе и лимитах."""
from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.registry.subscription import quota_windows, subscription_email
from vera_shared.redact_view import redact_view

from dashboard.console.overview_contracts import LimitView, PassportView


def _text(value: Any, limit: int = 128) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        return None
    return redact_view(value)


def broker_account_name(value: Any) -> str | None:
    """Имя учётки брокера в форме account_id (owner, claude-2); иное, в том числе email, — None."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", value):
        return None
    return value if redact_view(value) == value else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    # В БД и в сравнениях везде наивный UTC: смесь с aware роняла экран «Агенты».
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _limits(raw: Any) -> list[LimitView] | None:
    if not isinstance(raw, list):
        return None
    return [LimitView(window=window, percent_used=_number(w.get("percent_used")),
                      resets_at=_at(w.get("resets_at")), measured_at=_at(w.get("measured_at")))
            for w in quota_windows(raw) if (window := _text(w.get("window")))]


def _hardware(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out = {key: text for key in ("name", "os", "cpu", "gpu", "npu")
           if (text := _text(raw.get(key)))}
    if (ram := _number(raw.get("ram_gb"))) is not None:
        out["ram_gb"] = f"{ram:g}"
    return out


def passport_view(reg: OfficeExecutorRow | None) -> PassportView:
    """Ярлык аккаунта — email из самоотчёта (решение владельца #12715), показывается как есть."""
    if reg is None:
        return PassportView()
    model = reg.model if isinstance(reg.model, dict) else {}
    label, provider = subscription_email(reg.account_label), _text(reg.account_provider, 32)
    if provider and provider.casefold() in {"unknown", "none", "n/a"}:
        provider = None
    return PassportView(
        account_key=f"{provider}:{label}" if label and provider else None,
        account_label=label, account_provider=provider,
        broker_account=broker_account_name(getattr(reg, "broker_account", None)),
        plan=_text(reg.plan, 64), declared_model=_text(model.get("declared")),
        model_effort=_text(model.get("effort"), 32), hardware=_hardware(reg.hardware),
        limits=_limits(reg.limits), limits_source=_text(reg.limits_source, 16),
        limits_measured_at=reg.limits_measured_at)
