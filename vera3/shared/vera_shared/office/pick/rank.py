"""agents.pick v2 (O1, T1 §6.3): чистый выбор исполнителя без БД и модели.

Фильтр — только то, что требует T1: доказанный доступ к проекту, жив, лимит не исчерпан,
есть свободный слот. Ранжирование: уровень качества из правила типа задачи
(office_routing_rules.candidates), затем цена, затем загрузка. Уровень, которого нет в
правиле, не исключает исполнителя, а ставит его после названных (меньше преград, §0 п. 2).
Допуск отдельно не проверяется: доказанный доступ уже включает версию допуска
(access_truth.binding_holds). Время — aware UTC."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from vera_shared.office.routing.policy import RoutingRule

ALIVE_STATUSES = ("ready", "busy")
FULL_PERCENT = 100.0
#: меньше этого остатка в любом окне — новых разработчиков не запускаем (решение Дмитрия 01.01.2027)
RESERVE_PERCENT = 5.0
#: исполнитель брокера платит за вызов; сессия на подписке — нет (дополнительной цены нет)
PAID_RUNTIME_PREFIX = "aibroker-"

PickReason = Literal["picked", "no_project", "no_access", "none_free"]


@dataclass(frozen=True)
class PickCandidate:
    executor_id: str
    tier: str
    status: str
    ready_until: datetime | None
    quota_state: str
    runtime: str
    active_leases: int
    max_parallel: int
    projects: frozenset[str]
    limits: tuple[dict[str, Any], ...] = ()
    paused_until: datetime | None = None


@dataclass(frozen=True)
class Pick:
    reason: PickReason
    ranked: tuple[str, ...] = ()
    rule_version: int | None = None

    @property
    def executor_id(self) -> str | None:
        return self.ranked[0] if self.ranked else None


def _aware(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.utcoffset() is None else at.astimezone(UTC)


def _parse_at(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return _aware(raw)
    if isinstance(raw, str) and raw:
        try:
            return _aware(datetime.fromisoformat(raw.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def limits_exhausted(quota_state: str, limits: Iterable[dict[str, Any]], now: datetime) -> bool:
    """Исчерпан, если так говорит сервер или любое окно самоотчёта ≥100% и ещё не сброшено."""
    if quota_state == "exhausted":
        return True
    for window in limits:
        used = window.get("percent_used") if isinstance(window, dict) else None
        if not isinstance(used, int | float) or used < FULL_PERCENT:
            continue
        resets = _parse_at(window.get("resets_at"))
        if resets is None or resets > now:
            return True
    return False


def reserve_reached(quota_state: str, limits: Iterable[dict[str, Any]], now: datetime) -> bool:
    """Для нового запуска: осталось меньше RESERVE_PERCENT. Ровно столько — ещё можно."""
    return limits_exhausted(quota_state, [
        {**w, "percent_used": FULL_PERCENT} for w in limits
        if isinstance(w, dict) and isinstance(w.get("percent_used"), int | float)
        and FULL_PERCENT - w["percent_used"] < RESERVE_PERCENT], now)


def _alive(c: PickCandidate, now: datetime) -> bool:
    return (c.status in ALIVE_STATUSES and c.ready_until is not None
            and _aware(c.ready_until) > now
            and (c.paused_until is None or _aware(c.paused_until) <= now))


def _free(c: PickCandidate, now: datetime) -> bool:
    return (_alive(c, now) and not reserve_reached(c.quota_state, c.limits, now)
            and 0 <= c.active_leases < c.max_parallel)


def price_class(runtime: str) -> int:
    return 1 if runtime.startswith(PAID_RUNTIME_PREFIX) else 0


def pick(project: str | None, candidates: Iterable[PickCandidate], rule: RoutingRule | None,
         *, now: datetime) -> Pick:
    """Упорядоченные подходящие исполнители; первый — выбранный."""
    now = _aware(now)
    version = rule.version if rule else None
    if not project:
        return Pick("no_project", rule_version=version)
    with_access = [c for c in candidates if project in c.projects]
    if not with_access:
        return Pick("no_access", rule_version=version)
    free = [c for c in with_access if _free(c, now)]
    if not free:
        return Pick("none_free", rule_version=version)
    tiers = {tier: i for i, tier in enumerate(rule.tiers)} if rule else {}
    free.sort(key=lambda c: (tiers.get(c.tier, len(tiers)), price_class(c.runtime),
                             c.active_leases / c.max_parallel, c.executor_id))
    return Pick("picked", tuple(c.executor_id for c in free), version)


def current_rule(rules: Iterable[RoutingRule], task_type: str) -> RoutingRule | None:
    """Последняя активная версия правила типа задачи; нет правила — все уровни равны."""
    matching = [r for r in rules if r.active and r.task_type == task_type]
    return max(matching, key=lambda r: r.version) if matching else None
