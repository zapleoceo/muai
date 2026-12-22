"""Отказ от офера до accept: по ёмкости профиля брокера или по коду отказа брокера."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vera_shared.office.executors.broker_port import BrokerCapacity, RefusalCode
from vera_shared.office.ports.executor import DeclineReason

#: 503 (`disabled`) и 403 (`not_allowed`) — о профиле и ключе, а не о карточке: их исправят, и
#: карточку предложат снова
_REFUSAL_DECLINES: dict[RefusalCode, DeclineReason] = {
    "disabled": "disabled", "not_allowed": "disabled", "quota": "quota"}
QUOTA_RETRY = timedelta(minutes=15)
#: самый длинный лимит подписки недельный, дальше брокер сброс тоже не подтверждает: дата неверна
QUOTA_MAX = timedelta(days=8)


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


def named_reset(not_before: str | None, now: datetime) -> datetime | None:
    """Названный брокером сброс лимита (без зоны — UTC). Срока нет, он непонятен, уже
    прошёл или дальше QUOTA_MAX — None."""
    try:
        at = datetime.fromisoformat(not_before or "")
    except ValueError:
        return None
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return at if now < at <= now + QUOTA_MAX else None


def quota_until(not_before: str | None, now: datetime) -> datetime:
    """Конец паузы: названный сброс, а без него — короткая."""
    return named_reset(not_before, now) or now + QUOTA_RETRY


def refusal_decline(code: RefusalCode) -> DeclineReason:
    return _REFUSAL_DECLINES.get(code, "busy")
