"""SLA захвата: чистый расчёт по парам «создана, первый захват»."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

from dashboard.console import development_sla, repo
from dashboard.console.contracts import SlaView
from dashboard.console.inbox.marks import DECISION_SLA_MS, decision_samples

TARGET_S = 15
TARGET_PCT = 90


def percentile(ordered: list[float], pct: int) -> float | None:
    """Nearest-rank: без интерполяции, значение всегда из выборки."""
    if not ordered:
        return None
    rank = max(1, -(-len(ordered) * pct // 100))
    return round(ordered[rank - 1], 1)


def summarize(pairs: list[tuple[datetime, datetime | None]], now: datetime,
              window_days: int) -> SlaView:
    """Незахваченная задача моложе порога ещё не промах и в выборку не входит."""
    due = [(c, a) for c, a in pairs if a is not None or (now - c).total_seconds() > TARGET_S]
    waits = sorted(max((a - c).total_seconds(), 0.0) for c, a in due if a is not None)
    within = sum(1 for w in waits if w <= TARGET_S)
    return SlaView(
        window_days=window_days, target_s=TARGET_S, target_pct=TARGET_PCT,
        measured="first_claim", total=len(due), claimed=len(waits), within=within,
        share_pct=round(100 * within / len(due), 1) if due else None,
        median_s=percentile(waits, 50), p95_s=percentile(waits, 95),
        latest_at=max((max(c, a or c) for c, a in due), default=None))


async def sla_view(window_days: int) -> SlaView:
    now = utc_naive_now()
    async with get_session() as s:
        pairs = await repo.created_and_first_claim(s, now - timedelta(days=window_days))
        result = summarize(pairs, now, window_days)
        if window_days == 1:
            since = now - timedelta(days=1)
            samples = await decision_samples(s, since, now)
            result.inbox = development_sla.stage(DECISION_SLA_MS // 1000, len(samples),
                                                 sum(ok for _, _, ok in samples),
                                                 sum(ms is None for _, ms, _ in samples))
            result.development = await development_sla.report(s, since, now)
        return result
