"""What the passport of a session says about its subscription, in the shape of `QuotaUser` (docs/office-batches.md)."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Literal

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.executors.broker_quota import CLOCK_SKEW, Login

_PROVIDERS = {"anthropic": "claude", "claude": "claude", "openai": "codex", "chatgpt": "codex", "codex": "codex"}
_FIVE_HOURS = re.compile(r"5[\s-]?h(ours?)?( limit)?")
_WEEK = re.compile(r"(week(ly)?|7[\s-]?d(ays?)?)( limit)?( · all models)?")


@dataclass(frozen=True)
class SessionQuota:
    """A session by its own report."""
    login: Login
    last_account: BrokerAccount | None
    capacity_at: datetime


def provider_of(name: str | None) -> str | None:
    return _PROVIDERS.get((name or "").strip().casefold())


def subscription_of(provider: str | None, address: str | None) -> tuple[str, str] | None:
    """The address stays inside as a digest: it is only compared."""
    name = provider_of(provider)
    address = (address or "").strip().lower()
    return (name, sha256(address.encode()).hexdigest()) if name and address else None


def not_after(account: BrokerAccount | None, received: datetime) -> BrokerAccount | None:
    """A clock that is ahead would hide the cards given since the measurement: nothing is measured after it is received.
    A time beyond the allowed skew is no time at all, also after the clock here has caught up with it."""
    if account is None:
        return None

    def earlier(raw: str) -> str:
        try:
            at = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return raw  # `quota_view` calls it unknown
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
        if at > received + CLOCK_SKEW:
            return ""
        return received.isoformat() if at > received else raw

    return replace(account, quota_windows=tuple(
        replace(window, measured_at=earlier(window.measured_at)) for window in account.quota_windows))


def quota_user(row: OfficeExecutorRow, key: tuple[str, str], now: datetime, received: datetime) -> SessionQuota:
    """received: when the server got the report."""
    windows = _windows(row.limits or ()) if row.limits_source == "get_usage" else None
    account = BrokerAccount(row.executor_id, quota_windows=windows, fingerprint=key[1]) if windows else None
    return SessionQuota((key[0], row.executor_id), not_after(account, received), now)


def _windows(limits: Iterable[Any]) -> tuple[BrokerQuotaWindow, ...] | None:
    """A window of one model has no estimate of its own, so the fullest of them stands for the week.
    None: the report cannot be read, so nothing is known."""
    main: list[tuple[Literal["5h", "week"], float, str, str]] = []
    others = [0.0]
    for item in limits:
        label, used = str(item["window"]).strip().casefold(), item.get("percent_used")
        name: Literal["5h", "week"] | None = (
            "5h" if _FIVE_HOURS.fullmatch(label) else "week" if _WEEK.fullmatch(label) else None)
        known = isinstance(used, int | float) and isfinite(used) and 0 <= used <= 100
        if name is None:
            others += [float(used)] if known else []
        elif not known or not item.get("resets_at") or not item.get("measured_at"):
            return None
        else:
            main.append((name, float(used), item["resets_at"], item["measured_at"]))
    return tuple(BrokerQuotaWindow(name, max(used, *others) if name == "week" else used, resets, measured)
                 for name, used, resets, measured in main)
