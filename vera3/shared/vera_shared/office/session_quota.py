"""What the passport of a session says about its subscription, in the shape of `QuotaUser` (docs/office-batches.md)."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Literal

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.executors.broker_port import (
    BrokerAbsentWindow,
    BrokerAccount,
    BrokerQuotaWindow,
)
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


def not_after(account: BrokerAccount | None, received: datetime,
              first: Mapping[str, datetime]) -> BrokerAccount | None:
    """A clock that is ahead would hide the cards given since the measurement: nothing is measured after it is received.
    A time beyond the allowed skew is no time at all, also after the clock here has caught up with it.
    first: when a measurement came for the first time, by its own time. Its repeat is no newer."""
    if account is None:
        return None

    def earlier(raw: str) -> str:
        try:
            at = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return raw  # `quota_view` calls it unknown
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
        came = min(first.get(raw, received), received)
        if at > came + CLOCK_SKEW:
            return ""
        return came.isoformat() if at > came else raw

    return replace(account, quota_windows=tuple(
        replace(window, measured_at=earlier(window.measured_at)) for window in account.quota_windows))


def quota_user(row: OfficeExecutorRow, key: tuple[str, str], now: datetime,
               first: Mapping[str, datetime], measured: list[Any] | None = None) -> SessionQuota:
    """first: when the server got each measurement for the first time (`first_received`).

    measured: the last get_usage limits of this passport in its reports. A later report without
    limits says nothing new, so it does not erase them. Their age is checked as any other."""
    limits = row.limits if row.limits_source == "get_usage" else None
    if not limits and row.limits_source in (None, "unknown"):
        limits = measured
    windows = _windows(limits or ()) if limits else None
    account = BrokerAccount(row.executor_id, quota_windows=windows, fingerprint=key[1]) if windows else None
    return SessionQuota((key[0], row.executor_id), _weekly_only(key[0], not_after(account, now, first)), now)


def _weekly_only(provider: str, account: BrokerAccount | None) -> BrokerAccount | None:
    """Codex has a weekly limit only (owner, 27.12): no 5-hour window in its report means there is none."""
    windows = {window.window: window for window in account.quota_windows} if account else {}
    if provider != "codex" or "5h" in windows or "week" not in windows:
        return account
    return replace(account, absent_windows=(BrokerAbsentWindow("5h", windows["week"].measured_at),))


def first_received(reports: Iterable[tuple[datetime | None, Any]]) -> dict[str, datetime]:
    """By the time of a measurement, from the reports of one subscription, the oldest first."""
    first: dict[str, datetime] = {}
    for at, limits in reports:
        for window in limits if at and isinstance(limits, list) else ():
            if isinstance(window, dict) and isinstance(measured := window.get("measured_at"), str):
                first.setdefault(measured, at.replace(tzinfo=UTC))
    return first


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
