"""Pure E2 routing over server-verified snapshots; no offer or lease writes."""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from vera_shared.office.ports.executor import ExecutorStatus, QuotaState


@dataclass(frozen=True)
class RoutingRule:
    task_type: str
    version: int
    tiers: tuple[str, ...]
    active: bool = True


@dataclass(frozen=True)
class OwnerPin:
    executor_id: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class ExecutorSnapshot:
    executor_id: str
    tier: str
    status: ExecutorStatus
    quota_state: QuotaState
    ready_until: datetime | None
    projects_available: frozenset[str]
    active_leases: int
    max_parallel: int
    # Verified usable subscription models for the instance, not client claims.
    subscription_models: frozenset[str] = frozenset()
    paused_until: datetime | None = None


@dataclass(frozen=True)
class RoutingInput:
    task_type: str
    project: str
    offer_epoch: int
    # An authoritative policy adapter computes this independently of client Hello.
    authorized_executors: frozenset[str]
    live_lease: bool = False
    accepted: bool = False
    pin: OwnerPin | None = None


@dataclass(frozen=True)
class TriageAdvice:
    offer_epoch: int
    executor_id: str


Reason = Literal["ranked", "lease_or_accept", "no_rule", "none_eligible", "pin_unavailable"]


@dataclass(frozen=True)
class RoutingDecision:
    reason: Reason
    rule_version: int | None = None
    executor_ids: tuple[str, ...] = ()
    pinned_model: str | None = None


def _require_aware(at: datetime) -> datetime:
    if at.utcoffset() is None:
        raise ValueError("routing times must include a timezone")
    return at


def _eligible(view: ExecutorSnapshot, task: RoutingInput, now: datetime) -> bool:
    return (
        view.executor_id in task.authorized_executors
        and task.project in view.projects_available
        and view.status == "ready"
        and view.ready_until is not None
        and _require_aware(view.ready_until) > now
        and (view.paused_until is None or _require_aware(view.paused_until) <= now)
        and view.quota_state in ("ok", "low")
        and 0 <= view.active_leases < view.max_parallel
    )


def route(
    task: RoutingInput,
    rules: tuple[RoutingRule, ...],
    snapshots: tuple[ExecutorSnapshot, ...],
    *,
    now: datetime,
    advice: TriageAdvice | None = None,
) -> RoutingDecision:
    """Return ordered candidates; dispatcher still revalidates before leasing.

    An explicit pin fails closed if unavailable. Only current-epoch advice may
    reorder unpinned eligible candidates; the advice grants no permissions.
    """
    now = _require_aware(now)
    if task.live_lease or task.accepted:
        return RoutingDecision("lease_or_accept")
    matching = [rule for rule in rules if rule.active and rule.task_type == task.task_type]
    if not matching:
        return RoutingDecision("no_rule")
    rule = max(matching, key=lambda rule: rule.version)
    if sum(item.version == rule.version for item in matching) != 1:
        raise ValueError("routing rule version must be unique for each task type")
    ranks = {tier: idx for idx, tier in enumerate(rule.tiers)}
    if len(ranks) != len(rule.tiers):
        raise ValueError("routing rule tiers must be unique")
    if len({view.executor_id for view in snapshots}) != len(snapshots):
        raise ValueError("executor snapshot IDs must be unique")
    eligible = [view for view in snapshots if _eligible(view, task, now)]
    pin = task.pin
    if pin:
        if pin.executor_id is None and pin.model is None:
            raise ValueError("pin must name an executor or a subscription model")
        eligible = [
            view for view in eligible
            if (view.executor_id == pin.executor_id if pin.executor_id is not None
                else view.tier in ranks)
            and (pin.model is None or pin.model in view.subscription_models)
        ]
        if not eligible:
            return RoutingDecision("pin_unavailable", rule.version, pinned_model=pin.model)
    else:
        eligible = [view for view in eligible if view.tier in ranks]
    if not eligible:
        return RoutingDecision("none_eligible", rule.version)
    preferred = (
        advice.executor_id if pin is None and advice and advice.offer_epoch == task.offer_epoch
        else None
    )
    eligible.sort(key=lambda view: (
        view.executor_id != preferred, ranks.get(view.tier, len(ranks)), view.executor_id,
    ))
    return RoutingDecision(
        "ranked", rule.version, tuple(view.executor_id for view in eligible),
        pin.model if pin else None,
    )
