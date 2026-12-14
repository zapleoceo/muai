"""Отказ от офера до accept: по ёмкости профиля брокера или по коду отказа брокера."""
from __future__ import annotations

from vera_shared.office.executors.broker_port import BrokerCapacity, RefusalCode
from vera_shared.office.ports.executor import DeclineReason

#: 503 (`disabled`) — не «занят»; кода disabled в decline нет, поэтому `other`, как enabled=false
_REFUSAL_DECLINES: dict[RefusalCode, DeclineReason] = {
    "disabled": "other", "not_allowed": "other", "quota": "quota"}


def capacity_decline(cap: BrokerCapacity, active: int,
                     max_parallel: int) -> DeclineReason | None:
    """До accept офер непрозрачен (#8939): решаем только по свободному слоту брокера;
    проект сверяется после accept (no_workspace → fenced release)."""
    if not cap.enabled:
        return "other"
    if active >= max_parallel:
        return "busy"
    if cap.free <= 0:
        return "quota" if cap.waiting_quota > 0 else "busy"
    return None


def refusal_decline(code: RefusalCode) -> DeclineReason:
    return _REFUSAL_DECLINES.get(code, "busy")
