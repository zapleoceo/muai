"""SLA захвата (baseline п. 4): доля задач, захваченных исполнителем за ≤15 с.

Считается только реальный захват исполнителем: claim диспетчера, ACK, progress и
эскалация не считаются. До боевых оферов (E4) захват — первое `claimed`/`handoff_accept`
не-диспетчера (базовый замер старого пути); с E4 — только `offer_accepted`."""
from __future__ import annotations

import math
from dataclasses import dataclass

TARGET_S = 15.0
TARGET_SHARE = 0.9


@dataclass(frozen=True)
class SlaReport:
    tasks: int
    captured: int
    uncaptured: int
    within_target: int
    share_within_target: float | None
    p50_s: float | None
    p90_s: float | None
    p95_s: float | None
    p99_s: float | None
    meets_target: bool | None


def _percentile(sorted_values: list[float], q: float) -> float:
    """Ближайший ранг: значение, не меньше которого q доли выборки."""
    rank = max(1, math.ceil(q * len(sorted_values)))
    return sorted_values[rank - 1]


def sla_report(latencies: list[float | None], target_s: float = TARGET_S) -> SlaReport:
    """latencies: секунды до захвата на задачу, None — не захвачена в окне.

    Незахваченная задача считается промахом: доля — от всех задач, не от захваченных."""
    if any(x is not None and x < 0 for x in latencies):
        raise ValueError("latency cannot be negative")
    done = sorted(x for x in latencies if x is not None)
    total = len(latencies)
    within = sum(1 for x in done if x <= target_s)
    share = within / total if total else None
    pick = (lambda q: _percentile(done, q)) if done else (lambda q: None)
    return SlaReport(total, len(done), total - len(done), within, share,
                     pick(0.5), pick(0.9), pick(0.95), pick(0.99),
                     None if share is None else share >= TARGET_SHARE)
