"""Отказ от офера до accept: по ёмкости профиля брокера или по коду отказа брокера."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vera_shared.office.executors.broker_port import BrokerCapacity, RefusalCode
from vera_shared.office.ports.executor import DeclineReason

#: 503 (`disabled`) — не «занят», но и не навсегда: профиль включат, и карточку предложат снова
_REFUSAL_DECLINES: dict[RefusalCode, DeclineReason] = {
    "disabled": "disabled", "not_allowed": "other", "quota": "quota"}
QUOTA_RETRY = timedelta(minutes=15)
#: чуть дольше пятичасового окна подписки: неверная дата не выключит исполнителя надолго
QUOTA_MAX = timedelta(hours=6)


def capacity_decline(cap: BrokerCapacity, active: int,
                     max_parallel: int, offered: frozenset[str]) -> DeclineReason | None:
    """До accept офер непрозрачен (#8939): известны свободный слот брокера и проекты, по которым
    оферы вообще бывают (`offered` — канарейка). Брокер перечисляет только незанятые проекты:
    нет ни одного из `offered` — отказ до accept. Если свободна лишь часть, проект сверяется
    после accept (no_workspace → fenced release)."""
    if not cap.enabled:
        return "disabled"
    if active >= max_parallel:
        return "busy"
    if cap.free <= 0:
        return "quota" if cap.waiting_quota > 0 else "busy"
    if not cap.projects & offered:
        return "busy"
    return None


def quota_until(not_before: str | None, now: datetime) -> datetime:
    """Срок из run.waiting_quota (без зоны — UTC), не дальше QUOTA_MAX; непонятный — короткая
    пауза."""
    try:
        at = datetime.fromisoformat(not_before or "")
    except ValueError:
        return now + QUOTA_RETRY
    return min(at if at.tzinfo else at.replace(tzinfo=UTC), now + QUOTA_MAX)


def refusal_decline(code: RefusalCode) -> DeclineReason:
    return _REFUSAL_DECLINES.get(code, "busy")
