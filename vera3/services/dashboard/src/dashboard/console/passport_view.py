"""Паспорт v3 в сводке: самоотчёт сессии о модели, тарифе, аккаунте, железе и лимитах."""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.registry.subscription import quota_windows, subscription_email
from vera_shared.redact_view import redact_view

from dashboard.console.overview_contracts import LimitView, PassportView

Mask = Callable[[str], str]


def _text(value: Any, limit: int = 128, mask: Mask = redact_view) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        return None
    return mask(value)


def broker_account_name(value: Any, mask: Mask = redact_view) -> str | None:
    """Имя учётки брокера в форме account_id (owner, claude-2); иное, в том числе email, — None."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", value):
        return None
    return value if mask(value) == value else None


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


def _limits(raw: Any, mask: Mask) -> list[LimitView] | None:
    if not isinstance(raw, list):
        return None
    return [LimitView(window=window, percent_used=_number(w.get("percent_used")),
                      resets_at=_at(w.get("resets_at")), measured_at=_at(w.get("measured_at")))
            for w in quota_windows(raw) if (window := _text(w.get("window"), mask=mask))]


def named_by(model: Any, hardware: Any) -> tuple[str | None, str | None]:
    """Модель и компьютер из паспорта: всё, что нужно имени на карточке. Правила те же, что в `passport_view`."""
    model, hardware = (raw if isinstance(raw, dict) else {} for raw in (model, hardware))
    return _text(model.get("declared")), _text(hardware.get("name"))


def _hardware(raw: Any, mask: Mask) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out = {key: text for key in ("name", "os", "cpu", "gpu", "npu")
           if (text := _text(raw.get(key), mask=mask))}
    if (ram := _number(raw.get("ram_gb"))) is not None:
        out["ram_gb"] = f"{ram:g}"
    return out


def passport_view(reg: OfficeExecutorRow | Any | None, mask: Mask = redact_view) -> PassportView:
    """Ярлык аккаунта — email из самоотчёта (решение владельца #12715), показывается как есть.

    `mask` — та же маска с памятью на один запрос: у тысячи паспортов одни и те же модели и компьютеры."""
    if reg is None:
        return PassportView()
    model = reg.model if isinstance(reg.model, dict) else {}
    label, provider = subscription_email(reg.account_label), _text(reg.account_provider, 32, mask)
    if provider and provider.casefold() in {"unknown", "none", "n/a"}:
        provider = None
    return PassportView(
        account_key=f"{provider}:{label}" if label and provider else None,
        account_label=label, account_provider=provider,
        broker_account=broker_account_name(getattr(reg, "broker_account", None), mask),
        plan=_text(reg.plan, 64, mask), declared_model=_text(model.get("declared"), mask=mask),
        model_effort=_text(model.get("effort"), 32, mask), hardware=_hardware(reg.hardware, mask),
        limits=_limits(reg.limits, mask), limits_source=_text(reg.limits_source, 16, mask),
        limits_measured_at=reg.limits_measured_at)
