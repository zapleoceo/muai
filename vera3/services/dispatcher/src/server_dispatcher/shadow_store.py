"""Запись тени (миграция 105) — единственная таблица, в которую служба пишет в режиме shadow."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_dispatcher import DispatcherShadowRow as Shadow
from vera_shared.inbox.contracts import InboxItem

from server_dispatcher.decide import Decision
from server_dispatcher.trace import SLA_MS


@dataclass(frozen=True)
class SlaSummary:
    total: int
    in_time_share: float
    p95_ms: int
    fallback_share: float


async def seen(item_ids: list[int]) -> set[int]:
    if not item_ids:
        return set()
    async with get_session() as s:
        return set(await s.scalars(select(Shadow.item_id).where(Shadow.item_id.in_(item_ids))))


async def record(item: InboxItem, decision: Decision) -> bool:
    """Первое решение по входящему побеждает; повтор ничего не перезаписывает. True — записано."""
    verdict = decision.verdict
    proposal = ({"needs_reply": verdict.needs_reply, "task": verdict.task,
                 "same_task_id": verdict.same_task_id, "confidence": verdict.confidence}
                if verdict else {})
    values = {
        "item_id": item.id, "source_kind": item.source_kind, "source_ref": item.source_ref,
        "received_at": decision.received_at, "decided_at": decision.decided_at,
        "decision_ms": decision.decision_ms, "sla_state": decision.sla_state,
        "reaction": decision.reaction, "decided_by": decision.decided_by,
        "rules_version": decision.rules_version,
        "summary": verdict.summary if verdict else None,
        "reason": verdict.reason if verdict else None,
        "proposal": proposal, "attempts": decision.attempts, "steps": decision.steps,
    }
    async with get_session() as s:
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        result = await s.execute(
            insert(Shadow).values(**values).on_conflict_do_nothing(index_elements=[Shadow.item_id]))
        await s.commit()
    return bool(result.rowcount)


async def sla_summary(since: datetime) -> SlaSummary:
    async with get_session() as s:
        rows = (await s.execute(
            select(Shadow.decision_ms, Shadow.sla_state, Shadow.decided_by)
            .where(Shadow.decided_at >= since))).all()
    if not rows:
        return SlaSummary(0, 0.0, 0, 0.0)
    times = sorted(r.decision_ms for r in rows)
    fast = sum(1 for r in rows if r.decision_ms <= SLA_MS)
    fallback = sum(1 for r in rows if r.decided_by == "rule:model_unavailable")
    return SlaSummary(total=len(rows), in_time_share=fast / len(rows),
                      p95_ms=times[min(len(times) - 1, int(len(times) * 0.95))],
                      fallback_share=fallback / len(rows))
