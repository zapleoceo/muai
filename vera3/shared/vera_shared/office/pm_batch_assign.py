"""Read-only plan: which ready executor gets which package, and why the others wait.

Limits: project grants of the executor, free slots, host CPU/RAM slots, the shared account
quota (every window keeps at least RESERVE) and a single release slot. Nothing here takes a lease.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vera_shared.office.pm_batches import Grouping, Package

RESERVE = 0.10


@dataclass(frozen=True)
class Executor:
    executor_id: str
    account: str
    projects: frozenset[str]
    free_slots: int = 1
    ready: bool = True


@dataclass
class Plan:
    assigned: list[tuple[Package, str]] = field(default_factory=list)
    waiting_packages: dict[str, str] = field(default_factory=dict)
    waiting_cards: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Acceptance:
    package_id: str
    executor_id: str
    accepted: tuple[tuple[str, int], ...]
    returned: tuple[tuple[str, str], ...]

    @property
    def taken(self) -> bool:
        return bool(self.accepted)


def quota_ok(windows: dict[str, float] | None, reserve: float = RESERVE) -> bool:
    """Unknown quota is not a free quota."""
    return bool(windows) and all(left >= reserve for left in windows.values())


def _allowed(e: Executor, p: Package) -> bool:
    return all(project is not None and project in e.projects for project in p.projects)


def _reason(p: Package, executors: list[Executor],
            quotas: dict[str, dict[str, float]], reserve: float) -> str:
    granted = [e for e in executors if e.ready and _allowed(e, p)]
    if not granted:
        return "нет готового исполнителя с допуском к проекту"
    within = [e for e in granted if quota_ok(quotas.get(e.account), reserve)]
    if not within:
        return f"квота аккаунта ниже {int(reserve * 100)}% или неизвестна"
    return "все подходящие исполнители заняты"


def assign(grouping: Grouping, executors: list[Executor], *, quotas: dict[str, dict[str, float]],
           host_slots: int, release_busy: bool = False, reserve: float = RESERVE) -> Plan:
    """Independent packages go to different executors in parallel, best priority first."""
    plan = Plan(waiting_cards=dict(grouping.waiting))
    slots = {e.executor_id: e.free_slots for e in executors if e.ready}
    release_taken = release_busy
    for p in grouping.packages:
        if len(plan.assigned) >= host_slots:
            plan.waiting_packages[p.package_id] = "нет свободной ёмкости CPU/RAM"
            continue
        if p.release and release_taken:
            plan.waiting_packages[p.package_id] = "слот выпуска занят"
            continue
        fit = [e for e in executors if e.ready and slots.get(e.executor_id, 0) > 0
               and _allowed(e, p) and quota_ok(quotas.get(e.account), reserve)]
        if not fit:
            plan.waiting_packages[p.package_id] = _reason(p, executors, quotas, reserve)
            continue
        chosen = min(fit, key=lambda e: (-slots[e.executor_id], e.executor_id))
        slots[chosen.executor_id] -= 1
        release_taken = release_taken or p.release
        plan.assigned.append((p, chosen.executor_id))
    return plan


def accept(package: Package, executor_id: str, claims: dict[str, int | None]) -> Acceptance:
    """`claims`: task id -> fencing token of the executor's own confirmed claim, None if refused.
    Unconfirmed cards return to the queue; the package is taken only with at least one claim."""
    accepted, returned = [], []
    for c in package.cards:
        token = claims.get(c.task_id)
        if token is None:
            returned.append((c.task_id, "не подтверждена исполнителем"))
        else:
            accepted.append((c.task_id, token))
    return Acceptance(package.package_id, executor_id, tuple(accepted), tuple(returned))


def board(plan: Plan, acceptances: dict[str, Acceptance] | None = None) -> dict[str, Any]:
    """What Pult shows: package, executor, accepted cards and reasons to wait."""
    acceptances = acceptances or {}
    rows = []
    for p, executor_id in plan.assigned:
        a = acceptances.get(p.package_id)
        rows.append({
            "package": p.package_id, "executor": executor_id, "sequential": p.sequential,
            "state": "taken" if a and a.taken else "proposed",
            "cards": [{"task_id": c.task_id, "priority": c.priority, "acceptance": c.acceptance}
                      for c in p.cards],
            "accepted": [{"task_id": t, "fencing_token": f} for t, f in (a.accepted if a else ())],
            "returned": [{"task_id": t, "reason": r} for t, r in (a.returned if a else ())],
        })
    return {"packages": rows, "waiting_packages": dict(plan.waiting_packages),
            "waiting_cards": dict(plan.waiting_cards)}
